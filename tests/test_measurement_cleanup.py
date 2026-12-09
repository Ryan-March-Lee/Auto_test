import unittest

from application.ports.cancellation import CancellationMode, MeasurementCancelled
from application.errors import FailureRecord, MeasurementError
from application.measurements.cleanup import (
    attach_secondary_error,
    cleanup_facts,
    extend_cleanup_failures,
    finish_action,
    finish_cleanup,
    finish_local_action,
)
from application.ports.measurement_session import (
    CleanupRecord,
    CleanupStepStatus,
    SafetyCleanupError,
)


def _record(*, failed=False):
    return CleanupRecord(
        CleanupStepStatus.FAILED if failed else CleanupStepStatus.PERFORMED,
        CleanupStepStatus.PERFORMED,
        CleanupStepStatus.FAILED if failed else CleanupStepStatus.PERFORMED,
        errors=("close failed",) if failed else (),
    )


class MeasurementCleanupTests(unittest.TestCase):
    def test_cleanup_result_matrix_preserves_primary_identity_and_separate_facts(self):
        for primary in (
            None,
            MeasurementCancelled(CancellationMode.STOP, "用户停止"),
            MeasurementError("measurement failed"),
        ):
            for failed in (False, True):
                with self.subTest(primary=type(primary).__name__, cleanup_failed=failed):
                    record = _record(failed=failed)
                    cleanup_error = SafetyCleanupError(record)
                    calls = []

                    def cleanup():
                        calls.append(1)
                        if failed:
                            raise cleanup_error
                        return record

                    if primary is None and failed:
                        with self.assertRaises(SafetyCleanupError) as raised:
                            finish_cleanup(cleanup)
                        self.assertIs(raised.exception, cleanup_error)
                    else:
                        result = finish_cleanup(cleanup, primary=primary)
                        self.assertIs(result, record)
                    self.assertEqual(calls, [1])
                    if primary is None:
                        continue
                    if failed:
                        self.assertIs(primary.cleanup_error, cleanup_error)
                        self.assertIs(primary.cleanup_record, record)
                        self.assertTrue(any("清理失败" in note for note in primary.__notes__))
                    else:
                        self.assertFalse(hasattr(primary, "cleanup_error"))
                        self.assertIsNone(getattr(primary, "cleanup_record", None))
                    if isinstance(primary, MeasurementCancelled):
                        self.assertEqual(primary.reason, "用户停止")

    def test_unexpected_cleanup_failure_is_not_silently_ignored(self):
        unexpected = RuntimeError("unexpected cleanup")
        primary = MeasurementCancelled(CancellationMode.STOP, "用户停止")

        def cleanup():
            raise unexpected

        with self.assertRaises(RuntimeError) as raised:
            finish_cleanup(cleanup)
        self.assertIs(raised.exception, unexpected)
        finish_cleanup(cleanup, primary=primary)
        self.assertIs(primary.cleanup_error, unexpected)
        self.assertIsNone(primary.cleanup_record)

    def test_returned_failure_record_is_not_treated_as_success(self):
        record = _record(failed=True)
        primary = MeasurementError("measurement failed")
        result = finish_cleanup(lambda: record, primary=primary)
        self.assertIs(result, record)
        self.assertIs(primary.cleanup_record, record)
        self.assertIsInstance(primary.cleanup_error, SafetyCleanupError)
        with self.assertRaises(SafetyCleanupError):
            finish_cleanup(lambda: record)

    def test_unknown_cleanup_failure_is_persisted_as_failed_fact(self):
        primary = MeasurementError("measurement failed")
        error = RuntimeError("unexpected cleanup")
        finish_cleanup(lambda: (_ for _ in ()).throw(error), primary=primary)
        facts = cleanup_facts(primary, None)
        self.assertEqual(facts.state.value, "failed")
        self.assertIn("unexpected cleanup", facts.errors)

    def test_local_cleanup_failure_survives_successful_outer_cleanup(self):
        primary = MeasurementError("measurement failed")
        finish_action(
            lambda: (_ for _ in ()).throw(RuntimeError("rf off")), primary=primary
        )
        facts = cleanup_facts(primary, _record())
        self.assertEqual(facts.state.value, "failed")
        self.assertIn("rf off", facts.errors)

    def test_local_structured_failure_survives_successful_outer_record(self):
        record = _record(failed=True)
        primary = MeasurementError("measurement failed")
        finish_action(
            lambda: (_ for _ in ()).throw(SafetyCleanupError(record)), primary=primary
        )
        facts = cleanup_facts(primary, _record())
        self.assertEqual(facts.state.value, "failed")
        self.assertEqual(len(facts.errors), 1)
        self.assertIn("close failed", facts.errors[0])

    def test_cleanup_facts_deduplicates_unhashable_exceptions_by_identity(self):
        class UnhashableError(Exception):
            __hash__ = None

            def __eq__(self, other):
                return isinstance(other, UnhashableError)

        primary = MeasurementError("measurement failed")
        error = UnhashableError("rf off")
        extend_cleanup_failures(primary, (("RF", error),))
        extend_cleanup_failures(primary, (("duplicate", error),))
        facts = cleanup_facts(
            primary,
            _record(),
            additional_failures=(("additional duplicate", error),),
        )
        self.assertEqual(facts.state.value, "failed")
        self.assertEqual(facts.errors.count("rf off"), 1)
        self.assertEqual(primary.cleanup_failures, (("RF", error),))
        self.assertEqual(
            [note for note in primary.__notes__ if "rf off" in note],
            ["RF失败: rf off"],
        )

    def test_equal_but_distinct_cleanup_exceptions_are_not_merged(self):
        class EqualError(Exception):
            __hash__ = None

            def __eq__(self, other):
                return isinstance(other, EqualError)

        first = EqualError("same")
        second = EqualError("same")
        primary = MeasurementError("measurement failed")
        extend_cleanup_failures(primary, (("first", first), ("second", second)))
        record = CleanupRecord(
            CleanupStepStatus.PERFORMED,
            CleanupStepStatus.PERFORMED,
            CleanupStepStatus.PERFORMED,
            failures=(FailureRecord("recorded", first),),
        )
        facts = cleanup_facts(primary, record)
        self.assertEqual(facts.state.value, "failed")
        self.assertEqual(facts.errors, ("same", "same"))
        evidence = facts.evidence["failures"]
        self.assertEqual(len(evidence), 2)
        self.assertEqual(evidence[0]["action"], "second")
        self.assertEqual(evidence[1]["action"], "recorded")

    def test_finish_action_emits_one_action_qualified_note(self):
        primary = MeasurementError("measurement failed")
        error = RuntimeError("rf off")
        finish_action(lambda: (_ for _ in ()).throw(error), primary=primary, label="RF 关闭")
        self.assertEqual(primary.__notes__, ["RF 关闭失败: rf off"])

    def test_finish_local_action_reraises_observed_cancellation_after_success(self):
        cancellation = MeasurementCancelled(CancellationMode.STOP, "用户停止")

        def check():
            raise cancellation

        with self.assertRaises(MeasurementCancelled) as raised:
            finish_local_action(lambda: None, check_cancelled=check)
        self.assertIs(raised.exception, cancellation)

    def test_cancellation_during_failed_local_cleanup_keeps_its_identity(self):
        cancellation = MeasurementCancelled(CancellationMode.STOP, "用户停止")
        cleanup_error = RuntimeError("rf off failed")

        def fail_cleanup():
            raise cleanup_error

        checks = 0

        def check_cancelled():
            nonlocal checks
            checks += 1
            if checks == 2:
                raise cancellation

        with self.assertRaises(MeasurementCancelled) as raised:
            finish_local_action(
                fail_cleanup,
                check_cancelled=check_cancelled,
                label="RF 关闭",
            )

        self.assertIs(raised.exception, cancellation)
        self.assertIs(raised.exception.__cause__, cleanup_error)
        self.assertIs(raised.exception.cleanup_error, cleanup_error)
        self.assertEqual(
            raised.exception.cleanup_failures,
            (("RF 关闭", cleanup_error),),
        )
        facts = cleanup_facts(raised.exception, None)
        self.assertEqual(facts.state.value, "failed")
        self.assertEqual(facts.errors, ("rf off failed",))

    def test_cleanup_record_failures_alone_are_failed_and_keep_action_evidence(self):
        rf_error = RuntimeError("rf off failed")
        resource_error = RuntimeError("close failed")
        record = CleanupRecord(
            CleanupStepStatus.PERFORMED,
            CleanupStepStatus.PERFORMED,
            CleanupStepStatus.PERFORMED,
            failures=(
                FailureRecord("rf_output", rf_error),
                FailureRecord("resources", resource_error),
            ),
        )

        self.assertFalse(record.succeeded)
        self.assertEqual(record.errors, ("rf off failed", "close failed"))
        self.assertEqual(
            record.to_dict()["failures"],
            [
                {"action": "rf_output", "message": "rf off failed"},
                {"action": "resources", "message": "close failed"},
            ],
        )
        with self.assertRaises(SafetyCleanupError) as raised:
            finish_cleanup(lambda: record)
        self.assertIs(raised.exception.record, record)
        self.assertIn("rf_output: rf off failed", str(raised.exception))
        self.assertIn("resources: close failed", str(raised.exception))

    def test_secondary_failure_is_attached_without_replacing_primary(self):
        primary = MeasurementCancelled(CancellationMode.STOP, "用户停止")
        secondary = RuntimeError("partial registry down")
        attached = attach_secondary_error(
            primary, "partial_result_error", "部分结果保存失败", secondary
        )
        self.assertIs(attached, primary)
        self.assertIs(primary.partial_result_error, secondary)
        self.assertTrue(any("partial registry down" in note for note in primary.__notes__))
        self.assertEqual(primary.reason, "用户停止")


if __name__ == "__main__":
    unittest.main()
