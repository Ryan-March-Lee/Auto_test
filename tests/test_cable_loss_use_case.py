import unittest
import hashlib
from pathlib import Path
from types import SimpleNamespace

from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.dto import CableLossMeasurementRequest, validate_generated_measurement_id
from application.measurements import CableLossUseCase
from application.ports.measurement_session import (
    CleanupRecord,
    CleanupStepStatus,
    SafetyCleanupError,
)
from application.ports.stage_result_repository import (
    MeasurementStage,
    StageResultReference,
)
from application.dto.measurement_events import CheckpointEvent
from application.run_stages import StageResultNotRecorded
from domain.run.models import STAGE_CABLE_LOSS
from tests.contract_doubles import RecordingStageRecorder
from tests.fakes import RecordingSafetyCleanup, safety_cleanup_for


class _Instrument:
    def __init__(self, *, fail=False):
        self.measured = 0
        self.close_calls = 0
        self.fail = fail

    def set_frequency(self, _frequency): pass
    def set_power(self, _power): pass
    def rf_output_on(self): pass
    def set_center_frequency(self, _frequency): pass
    def set_span(self, _span): pass

    def measure_power_with_average(self):
        if self.fail:
            raise RuntimeError("measurement failed")
        self.measured += 1
        return -10.0

    def rf_output_off(self): pass

    def close_all(self, close_rf=False):
        self.close_calls += 1
        return []


class _Events:
    def __init__(self): self.events = []
    def publish(self, event): self.events.append(event)


class _Repository:
    def __init__(self): self.calls = []
    def save(self, result, **kwargs):
        self.calls.append((result, kwargs))
        return SimpleNamespace(run_directory=Path("saved-run"))


class _StageRepository:
    """阶段结果仓库替身：记录正式结果，返回可构造的阶段引用。"""

    def __init__(self):
        self.calls = []

    def save(self, stage, result):
        self.calls.append((stage, result))
        return StageResultReference(
            stage=stage,
            measurement_id=result.measurement_id,
            path=Path("stage-results") / "cable_loss" / f"{result.measurement_id}.json",
            sha256="0" * 64,
            size_bytes=0,
        )

    def save_canonical_bytes(self, stage, measurement_id, body, *, operation_id):
        self.calls.append((stage, measurement_id, body, operation_id))
        return StageResultReference(
            stage=stage,
            measurement_id=measurement_id,
            path=Path("stage-results") / str(stage) / f"{measurement_id}.json",
            sha256=hashlib.sha256(body).hexdigest(),
            size_bytes=len(body),
        )


class _FailingCompleteRecorder(RecordingStageRecorder):
    """引用登记失败的记录器替身：阶段文件已写入，运行记账失败。"""

    def __init__(self, run_id, error):
        super().__init__(run_id)
        self.error = error

    def complete_with_stage_result(
        self, stage, reference, *, description=None, now=None
    ):
        raise self.error


def _request(
    instrument,
    *,
    events=None,
    token=None,
    repository=None,
    recorder=None,
    stage_repository=None,
    frequencies=(1.0,),
    driver_enabled=True,
    safety_cleanup=None,
):
    configuration = {
        "test_frequencies": list(frequencies),
        "attenuator": {"type": "10dB"},
        "driver_enabled": driver_enabled,
    }
    return CableLossMeasurementRequest(
        configuration=configuration,
        context=SimpleNamespace(run_id="run-cable"),
        run_directory=Path("run-directory"),
        measurement_port=instrument,
        stage_recorder=recorder or RecordingStageRecorder("run-cable"),
        safety_cleanup=safety_cleanup or safety_cleanup_for(instrument),
        event_sink=events,
        cancellation_token=token,
        result_repository=repository or _Repository(),
        stage_result_repository=stage_repository or _StageRepository(),
        safety_options={"owns_measurement_port": True},
    )


class CableLossUseCaseTests(unittest.TestCase):
    def test_borrowed_measurement_port_is_not_closed(self):
        instrument = _Instrument()
        request = _request(instrument)
        borrowed_request = CableLossMeasurementRequest(
            configuration=request.configuration,
            context=request.context,
            run_directory=request.run_directory,
            measurement_port=request.measurement_port,
            stage_recorder=request.stage_recorder,
            safety_cleanup=request.safety_cleanup,
            result_repository=request.result_repository,
            stage_result_repository=request.stage_result_repository,
            safety_options={"owns_measurement_port": False},
        )
        use_case = CableLossUseCase(borrowed_request, sleep_fn=lambda _: None)
        use_case.measure_all_frequencies()
        use_case.continue_to_step2()
        self.assertEqual(instrument.close_calls, 0)

    def test_waits_then_continues_and_saves_only_completed_result(self):
        instrument = _Instrument()
        events = _Events()
        recorder = RecordingStageRecorder("run-cable")
        stage_repository = _StageRepository()
        use_case = CableLossUseCase(
            _request(
                instrument,
                events=events,
                recorder=recorder,
                stage_repository=stage_repository,
            ),
            sleep_fn=lambda _: None,
        )

        waiting = use_case.measure_all_frequencies()
        self.assertEqual(waiting.status.value, "waiting_for_continue")
        self.assertEqual(waiting.points, ())
        self.assertEqual(instrument.measured, 1)
        self.assertEqual(recorder.completed, [])
        self.assertEqual(recorder.started, [STAGE_CABLE_LOSS])
        self.assertEqual(stage_repository.calls, [])

        result = use_case.continue_to_step2()
        self.assertIn("cable_losses", result.to_dict())
        self.assertTrue(result.points)
        self.assertEqual(instrument.measured, 2)
        # 正式结果先写入独立阶段目录：带测量身份，运行目录只登记引用。
        [(stage, saved)] = stage_repository.calls
        self.assertIs(stage, MeasurementStage.CABLE_LOSS)
        self.assertEqual(
            saved.measurement_id,
            validate_generated_measurement_id(result.measurement_id),
        )
        self.assertEqual(
            recorder.result_paths(), {STAGE_CABLE_LOSS: f"inputs/{STAGE_CABLE_LOSS}.json"}
        )
        [(reference_stage, reference)] = recorder.stage_references
        self.assertEqual(reference_stage, STAGE_CABLE_LOSS)
        self.assertEqual(reference.measurement_id, result.measurement_id)
        self.assertEqual(
            result.result_reference["archive_path"], str(reference.path)
        )
        self.assertEqual(instrument.close_calls, 1)
        self.assertEqual(use_case.run_directory, Path("run-directory"))
        self.assertEqual(
            [event.checkpoint for event in events.events if isinstance(event, CheckpointEvent)],
            ["path1", "path2"],
        )

    def test_stop_while_waiting_cleans_up_and_does_not_measure_path2(self):
        instrument = _Instrument()
        use_case = CableLossUseCase(_request(instrument), sleep_fn=lambda _: None)
        use_case.measure_all_frequencies()

        use_case.stop_measurement()
        self.assertEqual(instrument.close_calls, 0)
        with self.assertRaises(MeasurementCancelled):
            use_case.finish_pending_stop()

        self.assertEqual(instrument.measured, 1)
        self.assertEqual(instrument.close_calls, 1)
        use_case.stop_measurement()
        use_case.finish_pending_stop()
        self.assertEqual(instrument.close_calls, 1)

    def test_step_pause_callback_is_called_once(self):
        instrument = _Instrument()
        prompts = []
        use_case = CableLossUseCase(_request(instrument), sleep_fn=lambda _: None)
        use_case.set_step_pause_callback(prompts.append)

        use_case.measure_all_frequencies()

        self.assertEqual(prompts, ["请连接路径2"])

    def test_stop_while_waiting_produces_a_cleanup_record(self):
        instrument = _Instrument()
        use_case = CableLossUseCase(_request(instrument), sleep_fn=lambda _: None)
        use_case.measure_all_frequencies()

        use_case.stop_measurement()
        with self.assertRaises(MeasurementCancelled):
            use_case.finish_pending_stop()

        record = use_case.last_cleanup_record
        self.assertIsNotNone(record)
        self.assertTrue(record.succeeded)
        self.assertEqual(instrument.close_calls, 1)

    def test_stop_cleanup_failure_remains_cancellation_with_failed_cleanup(self):
        class _CloseFailingInstrument(_Instrument):
            def close_all(self, close_rf=False):
                self.close_calls += 1
                raise RuntimeError("close")

        instrument = _CloseFailingInstrument()
        use_case = CableLossUseCase(_request(instrument), sleep_fn=lambda _: None)
        use_case.measure_all_frequencies()

        with self.assertRaises(MeasurementCancelled) as raised:
            use_case.finish_pending_stop()
        self.assertIs(raised.exception.cleanup_error.record, use_case.last_cleanup_record)

        record = use_case.last_cleanup_record
        self.assertIsNotNone(record)
        self.assertFalse(record.succeeded)
        self.assertIn("close", record.errors)
        stage, facts = use_case.stage_recorder.cancelled_cleanup[0]
        self.assertEqual(stage, STAGE_CABLE_LOSS)
        self.assertEqual(facts.state.value, "failed")

    def test_repeated_start_and_continue_are_rejected(self):
        use_case = CableLossUseCase(_request(_Instrument()), sleep_fn=lambda _: None)
        use_case.measure_all_frequencies()
        with self.assertRaisesRegex(RuntimeError, "已经开始"):
            use_case.measure_all_frequencies()
        use_case.continue_to_step2()
        with self.assertRaisesRegex(RuntimeError, "已经结束"):
            use_case.continue_to_step2()

    def test_path1_exception_makes_use_case_terminal(self):
        instrument = _Instrument(fail=True)
        use_case = CableLossUseCase(_request(instrument), sleep_fn=lambda _: None)

        with self.assertRaisesRegex(RuntimeError, "measurement failed"):
            use_case.measure_all_frequencies()
        with self.assertRaisesRegex(RuntimeError, "已经结束"):
            use_case.measure_all_frequencies()

    def test_result_repository_is_required(self):
        request = _request(_Instrument())
        request = CableLossMeasurementRequest(
            configuration=request.configuration,
            context=request.context,
            run_directory=request.run_directory,
            measurement_port=request.measurement_port,
            stage_recorder=request.stage_recorder,
            safety_cleanup=request.safety_cleanup,
        )
        with self.assertRaisesRegex(ValueError, "result_repository"):
            CableLossUseCase(request)

    def test_stage_result_repository_is_required(self):
        request = _request(_Instrument())
        request = CableLossMeasurementRequest(
            configuration=request.configuration,
            context=request.context,
            run_directory=request.run_directory,
            measurement_port=request.measurement_port,
            stage_recorder=request.stage_recorder,
            safety_cleanup=request.safety_cleanup,
            result_repository=request.result_repository,
        )
        with self.assertRaisesRegex(ValueError, "stage_result_repository"):
            CableLossUseCase(request)

    def test_measurement_port_is_required_before_other_dependencies(self):
        request = _request(_Instrument())
        request = CableLossMeasurementRequest(
            configuration=request.configuration,
            context=request.context,
            run_directory=request.run_directory,
            measurement_port=None,
            stage_recorder=request.stage_recorder,
            safety_cleanup=request.safety_cleanup,
        )
        with self.assertRaisesRegex(ValueError, "注入 measurement_port"):
            CableLossUseCase(request)

    def test_safety_cleanup_port_is_required(self):
        request = _request(_Instrument())
        request = CableLossMeasurementRequest(
            configuration=request.configuration,
            context=request.context,
            run_directory=request.run_directory,
            measurement_port=request.measurement_port,
            stage_recorder=request.stage_recorder,
            safety_cleanup=None,
            result_repository=request.result_repository,
        )
        with self.assertRaisesRegex(ValueError, "注入 safety_cleanup"):
            CableLossUseCase(request)

    def test_request_without_a_stage_recorder_is_rejected(self):
        """D1：结果只能落在运行目录，缺少阶段记录器的请求在构造期就失败。"""
        instrument = _Instrument()
        with self.assertRaisesRegex(ValueError, "stage_recorder"):
            CableLossMeasurementRequest(
                configuration={"test_frequencies": [1.0], "attenuator": {"type": "10dB"}},
                context=SimpleNamespace(run_id="run-cable"),
                run_directory=Path("run-directory"),
                measurement_port=instrument,
                stage_recorder=None,
                safety_cleanup=safety_cleanup_for(instrument),
            )

    def test_exception_is_cleaned_by_service_and_not_saved(self):
        instrument = _Instrument(fail=True)
        repository = _Repository()
        stage_repository = _StageRepository()
        use_case = CableLossUseCase(
            _request(instrument, repository=repository, stage_repository=stage_repository),
            sleep_fn=lambda _: None,
        )

        with self.assertRaisesRegex(RuntimeError, "measurement failed"):
            use_case.measure_all_frequencies()

        self.assertEqual(repository.calls, [])
        self.assertEqual(stage_repository.calls, [])
        self.assertEqual(instrument.close_calls, 1)

    def test_registration_failure_keeps_the_saved_stage_result(self):
        """阶段文件已提交后登记失败：不撤销正式结果，错误说明给出结果位置。"""
        stage_repository = _StageRepository()
        recorder = _FailingCompleteRecorder("run-cable", OSError("registry down"))
        use_case = CableLossUseCase(
            _request(_Instrument(), recorder=recorder, stage_repository=stage_repository),
            sleep_fn=lambda _: None,
        )
        use_case.measure_all_frequencies()

        with self.assertRaisesRegex(StageResultNotRecorded, "已保存到") as caught:
            use_case.continue_to_step2()

        # 正式结果确实已经写入阶段目录：登记失败不撤销这次保存，也不删除文件。
        [(stage, saved)] = stage_repository.calls
        self.assertIs(stage, MeasurementStage.CABLE_LOSS)
        self.assertEqual(
            caught.exception.reference.measurement_id, saved.measurement_id
        )
        self.assertIn(str(saved.measurement_id), str(caught.exception))
        self.assertIsNotNone(caught.exception.__cause__)
        # 运行阶段仍然收敛为 failed，错误说明里保留登记失败的原始原因。
        self.assertEqual([stage for stage, _error in recorder.failed], [STAGE_CABLE_LOSS])
        self.assertIn("registry down", recorder.failed[0][1])

    def test_path2_exception_leaves_use_case_terminal_and_does_not_clean_twice(self):
        instrument = _Instrument()
        repository = _Repository()
        stage_repository = _StageRepository()
        use_case = CableLossUseCase(
            _request(instrument, repository=repository, stage_repository=stage_repository),
            sleep_fn=lambda _: None,
        )
        use_case.measure_all_frequencies()
        instrument.fail = True

        with self.assertRaisesRegex(RuntimeError, "measurement failed"):
            use_case.continue_to_step2()

        self.assertEqual(stage_repository.calls, [])

        close_calls = instrument.close_calls
        use_case.stop_measurement()
        self.assertEqual(instrument.close_calls, close_calls)
        with self.assertRaisesRegex(RuntimeError, "已经结束"):
            use_case.continue_to_step2()
        with self.assertRaisesRegex(RuntimeError, "已经结束"):
            use_case.measure_all_frequencies()

    def test_cancelled_request_does_not_open_rf(self):
        instrument = _Instrument()
        token = CancellationToken()
        token.request_stop(reason="test")
        use_case = CableLossUseCase(_request(instrument, token=token), sleep_fn=lambda _: None)

        with self.assertRaises(MeasurementCancelled):
            use_case.measure_all_frequencies()

        self.assertEqual(instrument.measured, 0)
        self.assertEqual(instrument.close_calls, 1)

    def test_stop_saves_only_the_frequencies_with_both_paths(self):
        token = CancellationToken()

        class _StoppingInstrument(_Instrument):
            def measure_power_with_average(self):
                value = super().measure_power_with_average()
                if self.measured == 3:  # path1 两个频点 + path2 第一个频点
                    token.request_stop(reason="用户停止")
                    return value - 1.0
                return value

        instrument = _StoppingInstrument()
        recorder = RecordingStageRecorder("run-cable")
        use_case = CableLossUseCase(
            _request(
                instrument,
                token=token,
                recorder=recorder,
                frequencies=(1.0, 2.0),
                driver_enabled=False,
            ),
            sleep_fn=lambda _: None,
        )
        use_case.measure_all_frequencies()

        with self.assertRaises(MeasurementCancelled):
            use_case.continue_to_step2()

        self.assertEqual(len(recorder.partials), 1)
        stage, payload, path = recorder.partials[0]
        self.assertEqual(stage, STAGE_CABLE_LOSS)
        self.assertEqual(path, "results/cable_loss_partial.json")
        self.assertEqual(payload["status"], "cancelled")
        self.assertEqual(payload["termination"]["intent"], "stop")
        self.assertEqual(set(payload["cable_losses"]), {"1.0"})
        self.assertEqual(payload["cable_losses"]["1.0"], {
            "cable1": 5.0, "cable2": 5.0, "cable4": 1.0,
            "total_path1": 10.0, "total_path2": 11.0,
        })
        self.assertEqual(use_case.last_partial_result.status.value, "cancelled")
        self.assertEqual(len(use_case.last_partial_result.points), 1)
        self.assertIn(
            (STAGE_CABLE_LOSS, "用户停止"),
            recorder.cancelled,
        )

    def test_cleanup_and_partial_save_failures_are_separate_from_cancelled_terminal(self):
        token = CancellationToken()
        record = CleanupRecord(
            CleanupStepStatus.PERFORMED,
            CleanupStepStatus.PERFORMED,
            CleanupStepStatus.FAILED,
            errors=("close failed",),
        )
        cleanup = SafetyCleanupError(record)

        class _FailingPartialRecorder(RecordingStageRecorder):
            def save_partial(self, *args, **kwargs):
                raise RuntimeError("partial registry down")

        class _StoppingInstrument(_Instrument):
            def measure_power_with_average(self):
                value = super().measure_power_with_average()
                if self.measured == 3:
                    token.request_stop(reason="用户停止")
                return value

        recorder = _FailingPartialRecorder("run-cable")
        use_case = CableLossUseCase(
            _request(
                _StoppingInstrument(),
                token=token,
                recorder=recorder,
                frequencies=(1.0, 2.0),
                safety_cleanup=RecordingSafetyCleanup(error=cleanup),
            ),
            sleep_fn=lambda _: None,
        )
        use_case.measure_all_frequencies()
        with self.assertRaises(MeasurementCancelled) as raised:
            use_case.continue_to_step2()

        self.assertEqual(raised.exception.reason, "用户停止")
        self.assertIs(raised.exception.cleanup_error, cleanup)
        self.assertIsInstance(raised.exception.partial_result_error, RuntimeError)
        stage, facts = recorder.cancelled_cleanup[0]
        self.assertEqual(stage, STAGE_CABLE_LOSS)
        self.assertEqual(facts.state.value, "failed")
        self.assertEqual(facts.errors, record.errors)

    def test_unknown_cleanup_failure_is_recorded_as_failed_not_unknown(self):
        token = CancellationToken()
        token.request_stop(reason="用户停止")
        use_case = CableLossUseCase(
            _request(
                _Instrument(),
                token=token,
                safety_cleanup=RecordingSafetyCleanup(error=RuntimeError("cleanup bug")),
            ),
            sleep_fn=lambda _: None,
        )
        with self.assertRaises(MeasurementCancelled):
            use_case.measure_all_frequencies()
        _stage, facts = use_case.stage_recorder.cancelled_cleanup[0]
        self.assertEqual(facts.state.value, "failed")
        self.assertIn("cleanup bug", facts.errors)

    def test_unknown_cleanup_failure_without_primary_is_persisted_as_failed(self):
        use_case = CableLossUseCase(
            _request(
                _Instrument(),
                safety_cleanup=RecordingSafetyCleanup(error=RuntimeError("cleanup bug")),
            ),
            sleep_fn=lambda _: None,
        )
        use_case.measure_all_frequencies()
        with self.assertRaisesRegex(RuntimeError, "cleanup bug"):
            use_case.continue_to_step2()
        _stage, facts = use_case.stage_recorder.failed_cleanup[0]
        self.assertEqual(facts.state.value, "failed")
        self.assertIn("cleanup bug", facts.errors)

    def test_unexpected_partial_save_failure_still_cancels_the_stage(self):
        """部分结果保存抛出意外异常时，停止语义与终态都不改变。"""
        token = CancellationToken()

        class _FailingPartialRecorder(RecordingStageRecorder):
            def save_partial(self, *args, **kwargs):
                raise RuntimeError("partial registry down")

        class _StoppingInstrument(_Instrument):
            def measure_power_with_average(self):
                value = super().measure_power_with_average()
                if self.measured == 3:  # path1 两个频点 + path2 第一个频点
                    token.request_stop(reason="用户停止")
                return value

        recorder = _FailingPartialRecorder("run-cable")
        use_case = CableLossUseCase(
            _request(
                _StoppingInstrument(),
                token=token,
                recorder=recorder,
                frequencies=(1.0, 2.0),
            ),
            sleep_fn=lambda _: None,
        )
        use_case.measure_all_frequencies()

        with self.assertRaises(MeasurementCancelled) as raised:
            use_case.continue_to_step2()

        self.assertEqual(raised.exception.reason, "用户停止")
        self.assertIsInstance(raised.exception.partial_result_error, RuntimeError)
        self.assertTrue(any(stage == STAGE_CABLE_LOSS and "部分结果保存失败" in reason for stage, reason in recorder.cancelled))
        self.assertIsNotNone(recorder.cancelled_cleanup[0][1])
        self.assertIsNone(use_case.last_partial_result)
        # 停止后的用例已经结束，不能继续。
        with self.assertRaisesRegex(RuntimeError, "已经结束"):
            use_case.continue_to_step2()


class CableLossUseCaseS22ResumeInjectionTests(unittest.TestCase):
    """S2.2 用例续测依赖注入校验与两阶段接线确认闭环。"""

    def test_invalid_checkpoint_dependency_still_fails_at_construction(self):
        instrument = _Instrument()
        with self.assertRaises(TypeError):
            CableLossUseCase(
                _request(instrument),
                sleep_fn=lambda _: None,
                checkpoint=object(),
            )
        self.assertEqual(instrument.measured, 0)

    def test_injected_resume_dependencies_keep_stage_save_once_and_expose_state(self):
        import tempfile

        from application.dto.resume import CreateResumeTaskRequest, FrozenDocument, FrozenDocumentKind
        from application.resume.checkpoint import PointCommitAdapter
        from domain.resume.models import PlannedMeasurementGrid, StageTaskIdentity, build_stage_task_id, parse_stage_task_id
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteResumeStore.for_production(Path(tmp) / "resume.sqlite3")
            run_id = "run-cable"
            sid = build_stage_task_id(run_id, "cable_loss")
            _r, stage = parse_stage_task_id(sid)
            self.assertEqual(stage, "cable_loss")
            grid = PlannedMeasurementGrid(
                stage_task_id=sid,
                stage="cable_loss",
                frequencies=(1.0, 2.0),
                paths=("path1", "path2"),
            )
            store.create_task(
                CreateResumeTaskRequest(
                    identity=StageTaskIdentity.create(run_id, "cable_loss"),
                    grid=grid,
                    created_at="2026-12-25T01:02:03Z",
                    frozen_documents=(
                        FrozenDocument(
                            stage_task_id=sid,
                            kind=FrozenDocumentKind.CONFIG,
                            schema_version="1.0",
                            body=b'{"stage":"cable_loss"}',
                        ),
                    ),
                )
            )
            adapter = PointCommitAdapter(store, stage_task_id=sid)
            instrument = _Instrument()
            stage_repo = _StageRepository()
            recorder = RecordingStageRecorder(run_id)
            request = _request(
                instrument,
                frequencies=(1.0, 2.0),
                driver_enabled=True,
                recorder=recorder,
                stage_repository=stage_repo,
            )
            use_case = CableLossUseCase(
                request,
                sleep_fn=lambda _: None,
                checkpoint=adapter,
                resume_store=store,
                stage_task_id=sid,
                grid=grid,
            )
            self.assertIs(use_case._service.checkpoint, adapter)

            first = use_case.measure_all_frequencies()
            self.assertEqual(first.status.value, "waiting_for_continue")
            self.assertEqual(stage_repo.calls, [])
            state = use_case.resume_state()
            self.assertEqual(state.committed_valid_points, 2)
            self.assertEqual(state.pending_path, "path2")
            self.assertFalse(state.attempt_path2_confirmed)

            use_case.confirm_wiring("path2")
            second = use_case.continue_to_step2(confirmed_path="path2")
            self.assertEqual(second.status.value, "completed")
            self.assertEqual(len(second.points), 2)
            self.assertEqual(len(stage_repo.calls), 1)
            self.assertEqual(len(recorder.stage_references), 1)
            self.assertEqual(store.read_progress(sid).committed_valid_points, 4)

    def test_nonsequential_complete_paths_do_not_return_to_waiting(self):
        import tempfile

        from application.dto.resume import CreateResumeTaskRequest, FrozenDocument, FrozenDocumentKind
        from application.resume.checkpoint import PointCommitAdapter
        from domain.resume.models import PlannedMeasurementGrid, StageTaskIdentity, build_stage_task_id
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteResumeStore.for_production(Path(tmp) / "resume.sqlite3")
            sid = build_stage_task_id("run-cable", "cable_loss")
            grid = PlannedMeasurementGrid(
                stage_task_id=sid,
                stage="cable_loss",
                frequencies=(1.0, 2.0),
                paths=("path1", "path2"),
            )
            store.create_task(CreateResumeTaskRequest(
                identity=StageTaskIdentity.create("run-cable", "cable_loss"),
                grid=grid,
                created_at="2026-12-25T01:02:03Z",
                frozen_documents=(FrozenDocument(
                    stage_task_id=sid,
                    kind=FrozenDocumentKind.CONFIG,
                    schema_version="1.0",
                    body=b'{"stage":"cable_loss"}',
                ),),
            ))
            stage_repo = _StageRepository()
            recorder = RecordingStageRecorder("run-cable")
            request = _request(
                _Instrument(), frequencies=(1.0, 2.0), recorder=recorder,
                stage_repository=stage_repo,
            )
            use_case = CableLossUseCase(
                request,
                sleep_fn=lambda _: None,
                checkpoint=PointCommitAdapter(store, stage_task_id=sid),
                resume_store=store,
                stage_task_id=sid,
                grid=grid,
            )

            for path, frequency in (
                ("path2", 2.0), ("path1", 2.0),
                ("path2", 1.0), ("path1", 1.0),
            ):
                use_case._service.commit_path_point(
                    path, frequency, 0.5, path2_confirmed=True,
                )

            result = use_case.measure_all_frequencies()
            self.assertEqual(result.status.value, "completed")
            self.assertEqual(len(stage_repo.calls), 1)
            self.assertEqual(len(recorder.stage_references), 1)
            self.assertEqual(store.read_progress(sid).committed_valid_points, 4)


class S41CableLossFormalPublishUseCaseTests(unittest.TestCase):
    """S4.1 线损用例首次正式发布接入：复用意图发布、无 not_applicable/CSV/重复结果。"""

    def setUp(self):
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.run_id = "20261227T010203Z_ucable001"

    def _env(self):
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.stage_result_repository import FileStageResultRepository
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
        from application.run_stages import RunStageRecorder

        runs_repo = RunRepository(self.root / "runs")
        layout, _ = runs_repo.create_run({"run_id": self.run_id}, run_id=self.run_id)
        store = SqliteResumeStore(layout.resume_store_path, create_schema=True, journal_mode="WAL")
        stage_repo = FileStageResultRepository(paths=PathService(self.root))
        recorder = RunStageRecorder(runs_repo, self.run_id, stage_results=stage_repo)
        return store, stage_repo, runs_repo, recorder, layout

    def _seed_task(self, store, *, complete=True, transition=True):
        from application.dto.resume import CreateResumeTaskRequest, DeliveryTransitionRequest, FrozenDocument, FrozenDocumentKind
        from domain.resume.models import (
            CommittedPoint, CompletionMarkers, DeliveryFacts, LogicalPointIdentity,
            PlannedMeasurementGrid, ScanRound, ScanRoundStatus, StageTaskIdentity, TaskDeliveryStatus,
        )

        sid = f"{self.run_id}:cable_loss"
        grid = PlannedMeasurementGrid(
            stage_task_id=sid, stage="cable_loss", frequencies=(1.0,), paths=("path1", "path2")
        )
        store.create_task(CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(self.run_id, "cable_loss"),
            grid=grid, created_at="2026-12-27T01:02:03Z",
            frozen_documents=(FrozenDocument(
                stage_task_id=sid, kind=FrozenDocumentKind.CONFIG, schema_version="stage-config/1.0",
                body=b'{"run_config":{"driver_enabled":true}}',
            ),),
        ))
        pairs_to_do = (("path1", 1.0), ("path2", 1.0)) if complete else (("path1", 1.0),)
        for idx, (path, freq) in enumerate(pairs_to_do):
            last = idx == len(pairs_to_do) - 1
            done = (("path1", 1.0), ("path2", 1.0)) if last and complete else tuple(pairs_to_do[: idx + 1])
            store.commit_point(
                sid,
                CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=sid, measurement_type="cable_loss",
                        scan_round=1, frequency_ghz=freq, path=path,
                    ),
                    values={"loss_db": 1.5 if path == "path1" else 2.5, "raw_dbm": -1.5 if path == "path1" else -2.5},
                    valid=True, complete=True,
                ),
                markers=CompletionMarkers(stage_task_id=sid, scan_round=1, completed_path_frequencies=done),
                scan_round=ScanRound(
                    stage_task_id=sid, scan_round=1,
                    status=ScanRoundStatus.COMPLETED if last else ScanRoundStatus.IN_PROGRESS,
                    started_at="2026-12-27T01:02:03Z",
                    ended_at="2026-12-27T01:05:00Z" if last else None,
                ),
            )
        if transition and complete:
            dec = store.transition_delivery_status(DeliveryTransitionRequest(
                stage_task_id=sid, expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=DeliveryFacts(
                    valid_points_complete=True, grid_complete=True,
                    complete_valid_round_exists=True, protection_cleared=True,
                ),
            ))
            self.assertTrue(dec.allowed)
        return sid, grid

    def _use_case(self, store, stage_repo, recorder, layout, grid):
        from dataclasses import replace as dc_replace
        from application.resume.checkpoint import PointCommitAdapter

        sid = grid.stage_task_id
        req = dc_replace(
            _request(
                _Instrument(), frequencies=(1.0,), recorder=recorder,
                stage_repository=stage_repo, driver_enabled=True,
            ),
            context=SimpleNamespace(run_id=self.run_id),
            run_directory=layout.run_directory,
        )
        return CableLossUseCase(
            req, sleep_fn=lambda _: None,
            checkpoint=PointCommitAdapter(store, stage_task_id=sid),
            resume_store=store, stage_task_id=sid, grid=grid,
        )

    def test_pending_publish_resume_run_publishes_one_formal_result_without_artifacts(self):
        from domain.resume.models import TaskDeliveryStatus
        from domain.run.models import StageStatus
        from application.dto.measurement_results import measurement_result_from_document

        store, stage_repo, runs_repo, recorder, layout = self._env()
        sid, grid = self._seed_task(store, complete=True, transition=True)
        use_case = self._use_case(store, stage_repo, recorder, layout, grid)

        result = use_case.measure_all_frequencies()

        self.assertEqual(result.status.value, "completed")
        stage_dir = self.root / "test_results" / "cable_loss"
        files = list(stage_dir.glob("*.json"))
        self.assertEqual(len(files), 1)
        self.assertEqual(result.measurement_id, files[0].stem)
        self.assertEqual(Path(result.result_reference["archive_path"]), files[0])
        self.assertEqual(len(stage_repo.list_results("cable_loss")), 1)

        # manifest 仅一份正式引用，无 not_applicable / CSV / 报告产物，运行目录 results/ 无结果副本
        manifest = runs_repo.load_manifest(self.run_id)
        self.assertEqual(manifest.stage("cable_loss").status, StageStatus.COMPLETED)
        self.assertEqual(manifest.artifacts, ())
        run_results = list((layout.run_directory / "results").iterdir())
        self.assertEqual(run_results, [])

        # intent registered、TaskDeliveryStatus 为 PENDING_DELIVERY（非 DELIVERED）
        intents = store.read_publish_intents(sid)
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0]["status"], "registered")
        self.assertEqual(intents[0]["measurement_id"], result.measurement_id)
        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
        loaded = measurement_result_from_document(__import__("json").loads(files[0].read_text(encoding="utf-8")))
        self.assertEqual(loaded.measurement_id, result.measurement_id)

        # S4.1 用例首次发布停在 W1 事实组合（manifest 已登记 + intent 已登记 + 任务仍 PENDING_PUBLISH），
        # 对账窗口 W1(+W6) 按冻结表补 PENDING_PUBLISH→PENDING_DELIVERY 且不写第二份文件/不改 DELIVERED。
        from application.resume.formal_publish_intent import reconcile_publish_windows

        before_bytes = {p: p.read_bytes() for p in files}
        w = reconcile_publish_windows(store, stage_repo, recorder, "cable_loss", sid)
        self.assertEqual(w.window, "W1")
        self.assertIn("W6", w.windows)
        self.assertTrue(w.success)
        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_DELIVERY)
        self.assertEqual({p: p.read_bytes() for p in files}, before_bytes)
        self.assertEqual(store.read_summary(sid).delivery_status is TaskDeliveryStatus.DELIVERED, False)

    def test_measuring_with_all_points_rejected_by_save_without_files_or_intent(self):
        from domain.resume.models import TaskDeliveryStatus

        store, stage_repo, runs_repo, recorder, layout = self._env()
        sid, grid = self._seed_task(store, complete=True, transition=False)
        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)
        use_case = self._use_case(store, stage_repo, recorder, layout, grid)
        snap = store.read_formal_publish_snapshot(sid)

        # 用持久点直接构造正式 DTO 后尝试经 _save 发布（MEASURING 一律拒绝）
        from application.resume.formal_result_builder import build_formal_result

        doc = build_formal_result(snap).document
        from application.dto.measurement_results import measurement_result_from_document

        dto = measurement_result_from_document(doc)
        before_files = sorted(p for p in self.root.rglob("*") if p.is_file() and "test_results" in p.parts)
        with self.assertRaises(ValueError):
            use_case._save(dto)
        after_files = sorted(p for p in self.root.rglob("*") if p.is_file() and "test_results" in p.parts)
        self.assertEqual(after_files, before_files)
        self.assertEqual(store.read_publish_intents(sid), ())
        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)
        self.assertEqual(stage_repo.list_results("cable_loss"), ())


class _CableLossOrderInstrument(_Instrument):
    """记录真实清理顺序（signal_gen 非空使 SafetyCleanupAdapter 执行 rf_output_off）的仪器。"""

    signal_gen = object()

    def __init__(self, *, dbm=-10.0):
        super().__init__()
        self.dbm = dbm
        self.ops = []
        self.measured_freqs = []
        self._current_freq = 0.0

    def set_frequency(self, frequency):
        self._current_freq = float(frequency)
        self.ops.append(("set_frequency", float(frequency)))

    def set_power(self, power):
        self.ops.append(("set_power", power))

    def set_center_frequency(self, frequency):
        self.ops.append(("set_center_frequency", float(frequency)))

    def set_span(self, span):
        self.ops.append(("set_span", span))

    def rf_output_on(self):
        self.ops.append(("rf_output_on",))

    def rf_output_off(self):
        self.ops.append(("rf_output_off",))

    def measure_power_with_average(self):
        self.measured += 1
        self.measured_freqs.append(self._current_freq)
        self.ops.append(("measure_power", self._current_freq))
        return self.dbm

    def close_all(self, close_rf=False):
        self.close_calls += 1
        self.ops.append(("close_all", bool(close_rf)))
        return []


class CableLossS22N3CompletionRegressionTests(unittest.TestCase):
    """S2.2-N3（RB-N3）持久回归：越序提交双路径已齐后不得遗留 waiting 或跳过终结清理。

    生命周期与只读边界论证（对应复审解除条件 1 对 ``complete_existing`` 的论证要求）：
    - 本修复保持 S2.2 已冻结的 ``complete_existing`` 只读重入契约：任务在**调用前**已处
      ``PENDING_PUBLISH`` 且网格完成时，重入 ``run()`` 零仪器动作、零重复清理、零二次
      结果保存（既有 ``test_resume_cable_loss.py`` 以 ``operations == []`` 锁定该只读边界）。
    - 该只读边界安全成立的前提是：**任何首次使双路径到达完整状态的 ``run()`` 调用本身**
      绝不落入 ``waiting`` 分支，必须在当次 ``finally`` 中执行 ``finish_cleanup_with_events``
      终结清理（RF → 连接顺序由既有清理适配器保证，本步未改），不留未收尾现场给后续
      ``complete_existing``。本测试类覆盖越序 run 补齐与 finalize_existing 两类首次到达
      完整事实的入口均当次清理一次，且后续同实例/新实例重入幂等。
    """

    def setUp(self):
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    @staticmethod
    def _grid_and_docs(sid, freqs):
        from application.dto.resume import FrozenDocument, FrozenDocumentKind
        from domain.resume.models import PlannedMeasurementGrid

        grid = PlannedMeasurementGrid(
            stage_task_id=sid,
            stage="cable_loss",
            frequencies=tuple(float(f) for f in freqs),
            paths=("path1", "path2"),
        )
        docs = (FrozenDocument(
            stage_task_id=sid,
            kind=FrozenDocumentKind.CONFIG,
            schema_version="stage-config/1.0",
            body=b'{"run_config":{"driver_enabled":false}}',
        ),)
        return grid, docs

    def _create_task(self, base_dir: Path, run_id: str, freqs=(1.0, 2.0)):
        from application.dto.resume import CreateResumeTaskRequest
        from domain.resume.models import StageTaskIdentity, TaskDeliveryStatus
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        base_dir.mkdir(parents=True, exist_ok=True)
        db_path = base_dir / "resume.sqlite3"
        store = SqliteResumeStore.for_production(db_path)
        sid = f"{run_id}:cable_loss"
        grid, docs = self._grid_and_docs(sid, freqs)
        store.create_task(CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(run_id, "cable_loss"),
            grid=grid,
            created_at="2026-12-27T08:00:00Z",
            frozen_documents=docs,
        ))
        self.assertIs(store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)
        return db_path, store, sid, grid

    def _make_service(self, store, sid, grid, instrument, *, result_saver=None):
        from application.measurements.cable_loss_service import CableLossService
        from application.resume.checkpoint import PointCommitAdapter

        return CableLossService(
            {"test_frequencies": list(grid.frequencies), "driver_enabled": False},
            instrument,
            run_id=sid.rsplit(":", 1)[0],
            safety_cleanup=safety_cleanup_for(instrument),
            sleep_fn=lambda _: None,
            settle_delay_s=0.0,
            owns_measurement_port=True,
            checkpoint=PointCommitAdapter(store, stage_task_id=sid),
            resume_store=store,
            stage_task_id=sid,
            grid=grid,
            result_repository=result_saver,
        )

    @staticmethod
    def _list_saver(calls: list):
        def _save(result):
            calls.append(result)
            return result

        return _save

    def _assert_terminal_cleanup_order(self, instrument):
        """验证当次终结清理执行一次，且保持 RF 关闭在前、连接释放在后。"""
        self.assertEqual(instrument.close_calls, 1)
        self.assertEqual(instrument.ops[-1], ("close_all", False))
        close_idx = len(instrument.ops) - 1
        measure_indices = [
            i for i, op in enumerate(instrument.ops) if op[0] == "measure_power"
        ]
        last_measure = max(measure_indices) if measure_indices else -1
        rf_off_indices = [
            i for i, op in enumerate(instrument.ops) if op == ("rf_output_off",)
        ]
        self.assertTrue(rf_off_indices, "清理必须执行 RF 关闭")
        self.assertTrue(
            any(last_measure < i < close_idx for i in rf_off_indices),
            f"RF 关闭应发生在最后测量之后、连接释放之前: {instrument.ops}",
        )

    def test_out_of_order_run_path1_completes_with_cleanup_and_idempotent_reentry(self):
        from application.resume.formal_eligibility import check_formal_eligibility
        from domain.resume.models import TaskDeliveryStatus
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        db_path, store, sid, grid = self._create_task(
            self.root / "svc", "20261227T080100Z_s22n3svc"
        )
        seed = self._make_service(
            store, sid, grid, _CableLossOrderInstrument()
        )
        # 越序直接提交：path2 两个频点先全部落库，path1 只提交 1.0（缺 2.0）。
        seed.commit_path_point("path2", 1.0, 3.0, path2_confirmed=True)
        seed.commit_path_point("path2", 2.0, 3.5, path2_confirmed=True)
        seed.commit_path_point("path1", 1.0, 2.0, path2_confirmed=False)
        self.assertIs(store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)
        self.assertEqual(store.read_progress(sid).committed_valid_points, 3)
        self.assertFalse(seed.is_formal_result_complete())
        self.assertFalse(check_formal_eligibility(store, sid).eligible)

        # 首次完成调用：run(confirmed_path='path1') 补齐 path1@2.0（精确对应复审 D2）。
        inst_a = _CableLossOrderInstrument(dbm=-10.0)
        saver_a: list = []
        svc_a = self._make_service(
            store, sid, grid, inst_a, result_saver=self._list_saver(saver_a)
        )
        out1 = svc_a.run(confirmed_path="path1")

        self.assertNotEqual(out1.get("status"), "waiting")
        self.assertIn("cable_losses", out1)
        self.assertEqual(len(out1["cable_losses"]), 2)
        # 只补测 path1 缺失的 2.0，不重测 path2 或已提交点
        self.assertEqual(inst_a.measured_freqs, [2.0])
        self.assertIs(
            store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH
        )
        self.assertTrue(svc_a.is_formal_result_complete())

        # 当次终结清理确实执行且保持 RF → 连接顺序
        self.assertIsNotNone(svc_a.last_cleanup_record)
        self.assertTrue(svc_a.last_cleanup_record.succeeded)
        self.assertEqual(svc_a.last_cleanup_record.resources.name, "PERFORMED")
        self._assert_terminal_cleanup_order(inst_a)

        # 无重复点、正式资格成立且源轮次唯一（唯一完成轮次 1）
        self.assertEqual(store.read_progress(sid).committed_valid_points, 4)
        target_rows = [
            row for row in store.load_task(sid).points
            if row.point.kind == "target" and row.is_counted_valid_point
        ]
        self.assertEqual(len(target_rows), 4)
        self.assertEqual(store.read_publish_intents(sid), ())
        elig = check_formal_eligibility(store, sid)
        self.assertTrue(elig.eligible)
        self.assertIsNone(elig.reason_code)
        self.assertIsNotNone(elig.snapshot)
        source_rounds = elig.snapshot.get("source_rounds")
        self.assertIsInstance(source_rounds, dict)
        self.assertEqual(set(source_rounds), {"path1", "path2"})
        self.assertTrue(
            all(round_no == 1 for rounds in source_rounds.values() for round_no in rounds.values()),
            f"完成轮次必须唯一为 1: {source_rounds}",
        )
        self.assertEqual(len(saver_a), 1)

        # 同实例重复入口：返回完整结果（非 waiting），零重测、零二次保存、清理不重复触碰硬件
        ops_after_run1 = list(inst_a.ops)
        for call_kwargs in ({}, {"confirmed_path": "path1"}, {"confirmed_path": "path2"}):
            out_again = svc_a.run(**call_kwargs)
            self.assertNotEqual(out_again.get("status"), "waiting")
            self.assertIn("cable_losses", out_again)
            self.assertEqual(out_again["cable_losses"], out1["cable_losses"])
        self.assertEqual(inst_a.ops, ops_after_run1)
        self.assertEqual(inst_a.close_calls, 1)
        self.assertEqual(inst_a.measured_freqs, [2.0])
        self.assertEqual(len(saver_a), 1)

        # 新实例重复入口（全新持久 store 连接 + 全新服务/仪器实例）：
        reopened_store = SqliteResumeStore.for_production(db_path, create_schema=False)
        inst_b = _CableLossOrderInstrument(dbm=-10.0)
        saver_b: list = []
        svc_b = self._make_service(
            reopened_store, sid, grid, inst_b, result_saver=self._list_saver(saver_b)
        )
        for call_kwargs in ({}, {"confirmed_path": "path1"}):
            out_b = svc_b.run(**call_kwargs)
            self.assertNotEqual(out_b.get("status"), "waiting")
            self.assertEqual(out_b["cable_losses"], out1["cable_losses"])
        self.assertEqual(inst_b.ops, [])
        self.assertEqual(inst_b.measured_freqs, [])
        self.assertEqual(inst_b.close_calls, 0)
        self.assertEqual(saver_b, [])
        self.assertIs(
            reopened_store.read_summary(sid).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )
        self.assertEqual(reopened_store.read_progress(sid).committed_valid_points, 4)
        self.assertTrue(check_formal_eligibility(reopened_store, sid).eligible)

    def test_points_already_complete_finalize_existing_first_run_also_cleans_up(self):
        # 首次到达完整事实的另一入口：4 点与 COMPLETED 轮次已同事务落库，但交付状态尚未迁移
        # （如提交最后一笔后、transition 前进程退出），重启后 run() 走 finalize_existing
        # 在 0 重测下迁移 PENDING_PUBLISH 并返回完整结果，同样必须当次执行终结清理一次。
        from domain.resume.models import (
            CommittedPoint,
            CompletionMarkers,
            LogicalPointIdentity,
            ScanRound,
            ScanRoundStatus,
            TaskDeliveryStatus,
        )

        _db_path, store, sid, grid = self._create_task(
            self.root / "finalize", "20261227T080200Z_s22n3fin"
        )
        all_pairs = (
            ("path1", 1.0, 3.0), ("path1", 2.0, 3.2),
            ("path2", 1.0, 4.0), ("path2", 2.0, 4.2),
        )
        done: list[tuple[str, float]] = []
        for idx, (path, freq, loss) in enumerate(all_pairs):
            done.append((path, freq))
            last = idx == len(all_pairs) - 1
            store.commit_point(
                sid,
                CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=sid, measurement_type="cable_loss",
                        scan_round=1, frequency_ghz=freq, path=path,
                    ),
                    values={"loss_db": loss, "raw_dbm": -loss},
                    valid=True, complete=True,
                ),
                markers=CompletionMarkers(
                    stage_task_id=sid, scan_round=1,
                    completed_path_frequencies=tuple(done),
                ),
                scan_round=ScanRound(
                    stage_task_id=sid, scan_round=1,
                    status=(ScanRoundStatus.COMPLETED if last else ScanRoundStatus.IN_PROGRESS),
                    started_at="2026-12-27T08:00:00Z",
                    ended_at="2026-12-27T08:05:00Z" if last else None,
                ),
            )
        self.assertIs(store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)
        self.assertEqual(store.read_progress(sid).committed_valid_points, 4)

        inst = _CableLossOrderInstrument(dbm=-10.0)
        svc = self._make_service(store, sid, grid, inst)
        out = svc.run()
        self.assertNotEqual(out.get("status"), "waiting")
        self.assertIn("cable_losses", out)
        self.assertEqual(inst.measured_freqs, [])
        self.assertIs(
            store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH
        )
        self.assertTrue(svc.is_formal_result_complete())
        self._assert_terminal_cleanup_order(inst)

        # 首次已完成清理后，同实例/新实例重入幂等零动作
        ops_snapshot = list(inst.ops)
        self.assertEqual(svc.run()["cable_losses"], out["cable_losses"])
        self.assertEqual(inst.ops, ops_snapshot)

    def test_use_case_out_of_order_completion_publishes_once_and_reentry_is_idempotent(self):
        from dataclasses import replace as dc_replace

        from application.resume.checkpoint import PointCommitAdapter
        from application.run_stages import RunStageRecorder
        from application.dto.resume import CreateResumeTaskRequest
        from domain.resume.models import StageTaskIdentity, TaskDeliveryStatus
        from domain.run.models import StageStatus
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.stage_result_repository import FileStageResultRepository
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
        from tests.contract_doubles import RecordingStageRecorder

        base = self.root / "ucase"
        run_id = "20261227T080300Z_s22n3uc"
        runs_repo = RunRepository(base / "runs")
        layout, _ = runs_repo.create_run({"run_id": run_id}, run_id=run_id)
        store = SqliteResumeStore(layout.resume_store_path, create_schema=True, journal_mode="WAL")
        sid = f"{run_id}:cable_loss"
        grid, docs = self._grid_and_docs(sid, (1.0, 2.0))
        store.create_task(CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(run_id, "cable_loss"),
            grid=grid,
            created_at="2026-12-27T08:00:00Z",
            frozen_documents=docs,
        ))
        stage_repo = FileStageResultRepository(paths=PathService(base))

        def _make_uc(instrument, rec):
            req = dc_replace(
                _request(
                    instrument, frequencies=(1.0, 2.0), driver_enabled=False,
                    recorder=rec, stage_repository=stage_repo,
                    safety_cleanup=safety_cleanup_for(instrument),
                ),
                context=SimpleNamespace(run_id=run_id),
                run_directory=layout.run_directory,
            )
            return CableLossUseCase(
                req,
                sleep_fn=lambda _: None,
                checkpoint=PointCommitAdapter(store, stage_task_id=sid),
                resume_store=store,
                stage_task_id=sid,
                grid=grid,
            )

        # 越序种子：path2 全完，path1 仅 1.0（直接提交库，不经过仪器）
        seed_inst = _CableLossOrderInstrument()
        seed_uc = _make_uc(seed_inst, RecordingStageRecorder(run_id))
        seed_svc = seed_uc._service
        seed_svc.commit_path_point("path2", 1.0, 3.0, path2_confirmed=True)
        seed_svc.commit_path_point("path2", 2.0, 3.5, path2_confirmed=True)
        seed_svc.commit_path_point("path1", 1.0, 2.0, path2_confirmed=False)
        self.assertEqual(seed_inst.measured, 0)
        self.assertEqual(seed_inst.close_calls, 0)

        # 用例层首次完成：measure_all_frequencies(confirmed_path='path1') 直接 completed 并发布一次
        recorder = RunStageRecorder(runs_repo, run_id, stage_results=stage_repo)
        inst = _CableLossOrderInstrument(dbm=-10.0)
        uc = _make_uc(inst, recorder)
        result = uc.measure_all_frequencies(confirmed_path="path1")

        self.assertEqual(result.status.value, "completed")
        self.assertEqual(len(result.points), 2)
        self.assertEqual(inst.measured_freqs, [2.0])
        self.assertIsNotNone(uc.last_cleanup_record)
        self.assertTrue(uc.last_cleanup_record.succeeded)
        self._assert_terminal_cleanup_order(inst)
        self.assertIs(
            store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH
        )
        self.assertTrue(uc._service.is_formal_result_complete())

        stage_dir = base / "test_results" / "cable_loss"
        files = sorted(stage_dir.glob("*.json"))
        self.assertEqual(len(files), 1)
        self.assertEqual(result.measurement_id, files[0].stem)
        self.assertEqual(len(stage_repo.list_results("cable_loss")), 1)
        manifest = runs_repo.load_manifest(run_id)
        self.assertEqual(manifest.stage("cable_loss").status, StageStatus.COMPLETED)
        self.assertEqual(manifest.artifacts, ())
        intents = store.read_publish_intents(sid)
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0]["status"], "registered")
        self.assertEqual(intents[0]["measurement_id"], result.measurement_id)
        self.assertEqual(store.read_progress(sid).committed_valid_points, 4)

        saved_bytes = files[0].read_bytes()
        manifest_bytes_before = layout.manifest_path.read_bytes()

        # 同实例重复入口：用例已完成生命周期按冻结契约拒绝重复执行，且零副作用
        for action in (
            lambda: uc.measure_all_frequencies(confirmed_path="path1"),
            lambda: uc.continue_to_step2(confirmed_path="path2"),
        ):
            with self.assertRaises(RuntimeError):
                action()
        self.assertEqual(inst.close_calls, 1)
        self.assertEqual(inst.measured_freqs, [2.0])
        self.assertEqual(files[0].read_bytes(), saved_bytes)
        self.assertEqual(layout.manifest_path.read_bytes(), manifest_bytes_before)
        self.assertEqual(len(store.read_publish_intents(sid)), 1)

        # 新实例重复测量入口（发布前未登记运行 manifest 完成，直接命中已 registered intent
        # 的续发幂等分支）：不生成第二份正式结果、不新增 intent、不重测、不重复触碰硬件。
        inst_new = _CableLossOrderInstrument()
        uc_new = _make_uc(inst_new, RecordingStageRecorder(run_id))
        result_new = uc_new.measure_all_frequencies(confirmed_path="path1")
        self.assertEqual(result_new.status.value, "completed")
        self.assertEqual(result_new.measurement_id, result.measurement_id)
        self.assertEqual(inst_new.measured_freqs, [])
        self.assertEqual(inst_new.close_calls, 0)
        self.assertEqual(sorted(stage_dir.glob("*.json")), files)
        self.assertEqual(files[0].read_bytes(), saved_bytes)
        self.assertEqual(layout.manifest_path.read_bytes(), manifest_bytes_before)
        intents_after = store.read_publish_intents(sid)
        self.assertEqual(len(intents_after), 1)
        self.assertEqual(intents_after[0]["status"], "registered")
        self.assertEqual(store.read_progress(sid).committed_valid_points, 4)

    def test_incomplete_out_of_order_grid_still_waits_and_never_enters_formal_publish(self):
        from application.resume.formal_eligibility import check_formal_eligibility
        from domain.resume.models import TaskDeliveryStatus
        from domain.run.models import StageStatus
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.stage_result_repository import FileStageResultRepository
        from infrastructure.filesystem.paths import PathService
        from application.run_stages import RunStageRecorder
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
        from dataclasses import replace as dc_replace

        _db_path, store, sid, grid = self._create_task(
            self.root / "incomplete", "20261227T080400Z_s22n3inc"
        )
        seed = self._make_service(store, sid, grid, _CableLossOrderInstrument())
        # 越序部分提交：path2 只有 1.0（缺 2.0），path1 只有 1.0（缺 2.0）
        seed.commit_path_point("path2", 1.0, 3.0, path2_confirmed=True)
        seed.commit_path_point("path1", 1.0, 2.0, path2_confirmed=False)

        inst = _CableLossOrderInstrument(dbm=-10.0)
        saver: list = []
        svc = self._make_service(
            store, sid, grid, inst, result_saver=self._list_saver(saver)
        )
        out = svc.run(confirmed_path="path1")

        # 补齐 path1 后 path2 仍缺 2.0：必须保持 waiting，不产出 cable_losses，不执行终结清理
        self.assertEqual(out.get("status"), "waiting")
        self.assertNotIn("cable_losses", out)
        self.assertEqual(inst.measured_freqs, [2.0])
        self.assertEqual(inst.close_calls, 0)
        self.assertEqual(saver, [])
        self.assertIs(
            store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING
        )
        self.assertFalse(svc.is_formal_result_complete())
        self.assertEqual(store.read_progress(sid).committed_valid_points, 3)
        self.assertEqual(store.read_publish_intents(sid), ())

        # 路径 2 未确认重启后 run() 仍走等待（不自动开测路径 2），资格门拒绝
        inst_wait = _CableLossOrderInstrument()
        svc_wait = self._make_service(store, sid, grid, inst_wait)
        out_wait = svc_wait.run()
        self.assertEqual(out_wait.get("status"), "waiting")
        self.assertEqual(inst_wait.ops, [])
        self.assertIs(
            store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING
        )
        elig = check_formal_eligibility(store, sid)
        self.assertFalse(elig.eligible)
        self.assertEqual(elig.reason_code, "stage_not_publishable")

        # 用例层不完整越序网格：同样返回 waiting_for_continue、零正式文件、零 intent
        run_id = "20261227T080600Z_s22n3uc"
        runs_repo = RunRepository(self.root / "uc_inc" / "runs")
        layout, _ = runs_repo.create_run({"run_id": run_id}, run_id=run_id)
        uc_store = SqliteResumeStore(layout.resume_store_path, create_schema=True, journal_mode="WAL")
        u_sid = f"{run_id}:cable_loss"
        u_grid, u_docs = self._grid_and_docs(u_sid, (1.0, 2.0))
        from application.dto.resume import CreateResumeTaskRequest
        from domain.resume.models import StageTaskIdentity

        uc_store.create_task(CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(run_id, "cable_loss"),
            grid=u_grid, created_at="2026-12-27T08:00:00Z", frozen_documents=u_docs,
        ))
        from application.resume.checkpoint import PointCommitAdapter

        seed_svc2 = self._make_service(
            uc_store, u_sid, u_grid, _CableLossOrderInstrument()
        )
        self.assertIsNotNone(PointCommitAdapter)
        seed_svc2.commit_path_point("path2", 1.0, 3.0, path2_confirmed=True)
        seed_svc2.commit_path_point("path1", 1.0, 2.0, path2_confirmed=False)

        stage_repo = FileStageResultRepository(paths=PathService(self.root / "uc_inc"))
        recorder = RunStageRecorder(runs_repo, run_id, stage_results=stage_repo)
        inst_uc = _CableLossOrderInstrument(dbm=-10.0)
        req = dc_replace(
            _request(
                inst_uc, frequencies=(1.0, 2.0), driver_enabled=False,
                recorder=recorder, stage_repository=stage_repo,
                safety_cleanup=safety_cleanup_for(inst_uc),
            ),
            context=SimpleNamespace(run_id=run_id),
            run_directory=layout.run_directory,
        )
        uc = CableLossUseCase(
            req, sleep_fn=lambda _: None,
            checkpoint=PointCommitAdapter(uc_store, stage_task_id=u_sid),
            resume_store=uc_store, stage_task_id=u_sid, grid=u_grid,
        )
        result = uc.measure_all_frequencies(confirmed_path="path1")
        self.assertEqual(result.status.value, "waiting_for_continue")
        self.assertEqual(result.points, ())
        self.assertIs(
            uc_store.read_summary(u_sid).delivery_status, TaskDeliveryStatus.MEASURING
        )
        self.assertEqual(uc_store.read_publish_intents(u_sid), ())
        self.assertEqual(
            list((self.root / "uc_inc" / "test_results" / "cable_loss").glob("*.json"))
            if (self.root / "uc_inc" / "test_results" / "cable_loss").exists() else [],
            [],
        )
        manifest = runs_repo.load_manifest(run_id)
        self.assertNotEqual(manifest.stage("cable_loss").status, StageStatus.COMPLETED)
        self.assertFalse(check_formal_eligibility(uc_store, u_sid).eligible)
        self.assertIsNotNone(layout)


if __name__ == "__main__":
    unittest.main()
