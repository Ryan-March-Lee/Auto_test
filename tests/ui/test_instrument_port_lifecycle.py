"""PG-04 D2：仪器端口清理与阶段结算的无状态纯工具契约。"""

import unittest

from presentation.qt.instrument_port_lifecycle import (
    close_instrument_port,
    describe_cleanup_errors,
    settle_instrument_stage,
)


class CloseInstrumentPortTests(unittest.TestCase):
    def test_none_port_requires_no_cleanup(self):
        self.assertEqual(close_instrument_port(None), ())

    def test_close_all_is_preferred_and_always_closes_rf(self):
        class _Port:
            def __init__(self):
                self.close_calls = []
                self.shutdown_calls = 0

            def close_all(self, *, close_rf=False):
                self.close_calls.append(close_rf)
                return []

            def safe_shutdown(self):
                self.shutdown_calls += 1

        port = _Port()
        self.assertEqual(close_instrument_port(port), ())
        self.assertEqual(port.close_calls, [True])
        self.assertEqual(port.shutdown_calls, 0)

    def test_safe_shutdown_is_used_when_close_all_is_absent(self):
        class _Port:
            def __init__(self):
                self.shutdown_calls = 0

            def safe_shutdown(self):
                self.shutdown_calls += 1

        port = _Port()
        self.assertEqual(close_instrument_port(port), ())
        self.assertEqual(port.shutdown_calls, 1)

    def test_port_without_cleanup_entry_requires_no_release(self):
        self.assertEqual(close_instrument_port(object()), ())

    def test_close_all_preserves_structured_errors(self):
        failure = RuntimeError("RF 未确认关闭")

        class _Port:
            def close_all(self, *, close_rf=False):
                return [None, failure, "电源仍在输出"]

        errors = close_instrument_port(_Port())
        self.assertIs(errors[0], failure)
        self.assertIsInstance(errors[1], RuntimeError)
        self.assertEqual(str(errors[1]), "电源仍在输出")

    def test_single_exception_result_is_preserved(self):
        failure = ValueError("关闭失败")

        class _Port:
            def close_all(self, *, close_rf=False):
                return failure

        self.assertEqual(close_instrument_port(_Port()), (failure,))

    def test_unverifiable_close_result_is_treated_as_failure(self):
        class _Port:
            def close_all(self, *, close_rf=False):
                return object()

        errors = close_instrument_port(_Port())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], RuntimeError)
        self.assertIn("无法判定", str(errors[0]))

    def test_close_all_exception_is_returned_as_cleanup_error(self):
        class _Port:
            def close_all(self, *, close_rf=False):
                raise RuntimeError("连接已损坏")

        errors = close_instrument_port(_Port())
        self.assertEqual(len(errors), 1)
        self.assertEqual(str(errors[0]), "连接已损坏")

    def test_safe_shutdown_exception_is_returned_as_cleanup_error(self):
        class _Port:
            def safe_shutdown(self):
                raise OSError(" transport 已断开")

        errors = close_instrument_port(_Port())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], OSError)


class SettleInstrumentStageTests(unittest.TestCase):
    def test_none_port_is_already_settled(self):
        self.assertEqual(settle_instrument_stage(None), ())

    def test_successful_end_stage_is_reusable(self):
        class _Port:
            def __init__(self):
                self.end_stage_calls = 0

            def end_stage(self):
                self.end_stage_calls += 1

        port = _Port()
        self.assertEqual(settle_instrument_stage(port), ())
        self.assertEqual(port.end_stage_calls, 1)

    def test_missing_or_noncallable_end_stage_cannot_confirm_reuse(self):
        self.assertIsNone(settle_instrument_stage(object()))

        class _Port:
            end_stage = None

        self.assertIsNone(settle_instrument_stage(_Port()))

    def test_end_stage_exception_requires_full_close(self):
        failure = RuntimeError("RF 未确认关闭")

        class _Port:
            def end_stage(self):
                raise failure

        self.assertEqual(settle_instrument_stage(_Port()), (failure,))


class DescribeCleanupErrorsTests(unittest.TestCase):
    def test_empty_errors_produce_empty_text(self):
        self.assertEqual(describe_cleanup_errors([]), "")

    def test_every_failure_is_formatted_in_order(self):
        text = describe_cleanup_errors(
            [RuntimeError("RF 失败"), ValueError("电源失败"), RuntimeError()]
        )
        self.assertEqual(
            text,
            "RuntimeError: RF 失败；ValueError: 电源失败；RuntimeError",
        )


if __name__ == "__main__":
    unittest.main()
