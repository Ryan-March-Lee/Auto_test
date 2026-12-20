import unittest
from unittest.mock import patch

from pyvisa import constants, errors

from instrument.transport import (
    MockScpiTransport,
    ScpiTransportError,
    ScpiTransportTimeoutError,
    VisaScpiTransport,
)
from instrument.transport.visa_transport import (
    is_scpi_recorder_failure,
    is_visa_transfer_failure,
)


class MockScpiTransportTests(unittest.TestCase):
    def test_records_order_and_returns_configured_response(self):
        transport = MockScpiTransport({"MEAS?": "1.25"})
        transport.write("CONF")
        self.assertEqual(transport.query("MEAS?"), "1.25")
        transport.write("OUTP OFF")
        self.assertEqual(
            transport.operations,
            [("write", "CONF"), ("query", "MEAS?"), ("write", "OUTP OFF")],
        )

    def test_missing_response_is_explicit_transport_error(self):
        with self.assertRaisesRegex(ScpiTransportError, "未配置 SCPI 查询响应"):
            MockScpiTransport().query("*IDN?")

    def test_rejects_empty_commands_before_recording_an_operation(self):
        transport = MockScpiTransport()
        with self.assertRaises(ValueError):
            transport.write("  ")
        with self.assertRaises(ValueError):
            transport.query("")
        self.assertEqual(transport.operations, [])

    def test_mock_can_inject_a_specific_write_exception_with_context(self):
        cause = RuntimeError("device rejected command")
        transport = MockScpiTransport(fail_on_write=cause)
        with self.assertRaises(ScpiTransportError) as raised:
            transport.write("CONF")
        self.assertEqual(raised.exception.operation, "write")
        self.assertIs(raised.exception.original_error, cause)

    def test_mock_preserves_injected_timeout_type_with_context(self):
        cause = ScpiTransportTimeoutError("injected timeout")
        transport = MockScpiTransport(fail_on_query=cause)
        with self.assertRaises(ScpiTransportTimeoutError) as raised:
            transport.query("MEAS?")
        self.assertEqual(raised.exception.operation, "query")
        self.assertEqual(raised.exception.command_summary, "MEAS?")
        self.assertIs(raised.exception.original_error, cause)

    def test_query_response_must_be_text(self):
        with self.assertRaises(ScpiTransportError):
            MockScpiTransport({"MEAS?": 1.25}).query("MEAS?")

    def test_timeout_is_configurable_without_sleeping(self):
        transport = MockScpiTransport(timeout_s=1.5, timeout_on_query="MEAS?")
        with self.assertRaisesRegex(ScpiTransportTimeoutError, "1.5s"):
            transport.query("MEAS?")
        self.assertEqual(transport.operations, [("query", "MEAS?")])

    def test_timeout_can_be_changed_for_the_next_operation(self):
        transport = MockScpiTransport()
        transport.set_timeout_s(1.25)
        self.assertEqual(transport.timeout_s, 1.25)
        with self.assertRaises(ValueError):
            transport.set_timeout_s(float("inf"))

    def test_close_is_idempotent(self):
        transport = MockScpiTransport()
        transport.close()
        transport.close()
        self.assertTrue(transport.closed)
        self.assertEqual(transport.close_count, 1)

    def test_failed_close_remains_retryable_but_rejects_operations(self):
        transport = MockScpiTransport(fail_on_close=True)
        with self.assertRaises(ScpiTransportError):
            transport.close()
        self.assertFalse(transport.closed)
        with self.assertRaises(ScpiTransportError):
            transport.write("AFTER CLOSE")
        with self.assertRaises(ScpiTransportError):
            transport.query("AFTER CLOSE")
        transport.fail_on_close = None
        transport.close()
        transport.close()
        self.assertTrue(transport.closed)
        self.assertEqual(transport.close_count, 2)

    def test_mock_close_retry_allows_timeout_but_confirmed_close_does_not(self):
        transport = MockScpiTransport(fail_on_close=True)
        with self.assertRaises(ScpiTransportError):
            transport.close()
        transport.set_timeout_s(1.0)
        transport.fail_on_close = None
        transport.close()
        with self.assertRaises(ScpiTransportError):
            transport.set_timeout_s(2.0)
        self.assertEqual(transport.timeout_s, 1.0)

    def test_mock_does_not_construct_resource_manager(self):
        with patch("pyvisa.ResourceManager", side_effect=AssertionError("VISA")):
            transport = MockScpiTransport({"*IDN?": "MOCK"})
            self.assertEqual(transport.query("*IDN?"), "MOCK")


class VisaScpiTransportTests(unittest.TestCase):
    class Resource:
        def __init__(self):
            self.timeout = None
            self.calls = []
            self.response = "OK"

        def write(self, command):
            self.calls.append(("write", command))

        def query(self, command):
            self.calls.append(("query", command))
            return self.response

        def close(self):
            self.calls.append(("close",))

    def test_wraps_resource_and_configures_timeout(self):
        resource = self.Resource()
        transport = VisaScpiTransport(resource, timeout_s=2.5)
        transport.write("CONF")
        self.assertEqual(transport.query("MEAS?"), "OK")
        self.assertEqual(resource.timeout, 2500)
        self.assertEqual(resource.calls[:2], [("write", "CONF"), ("query", "MEAS?")])

    def test_rejects_empty_commands_before_touching_resource(self):
        resource = self.Resource()
        transport = VisaScpiTransport(resource)
        with self.assertRaises(ValueError):
            transport.write(" ")
        with self.assertRaises(ValueError):
            transport.query("")
        self.assertEqual(resource.calls, [])

    def test_updates_resource_timeout_for_each_operation_timeout(self):
        resource = self.Resource()
        transport = VisaScpiTransport(resource, timeout_s=2.5)
        transport.set_timeout_s(1.25)
        self.assertEqual(resource.timeout, 1250)
        self.assertEqual(transport.timeout_s, 1.25)

    def test_translates_timeout_and_closes_once(self):
        resource = self.Resource()

        def timeout(_command):
            raise TimeoutError("timed out")

        resource.query = timeout
        transport = VisaScpiTransport(resource)
        with self.assertRaises(ScpiTransportTimeoutError):
            transport.query("MEAS?")
        transport.close()
        transport.close()
        self.assertEqual(transport.close_count, 1)

    def test_translates_pyvisa_timeout_error_code(self):
        resource = self.Resource()
        resource.query = lambda _command: (_ for _ in ()).throw(
            errors.VisaIOError(constants.StatusCode.error_timeout)
        )
        transport = VisaScpiTransport(resource)
        with self.assertRaises(ScpiTransportTimeoutError):
            transport.query("MEAS?")

    def test_translates_non_timeout_visa_error(self):
        resource = self.Resource()
        resource.write = lambda _command: (_ for _ in ()).throw(
            errors.VisaIOError(constants.StatusCode.error_system_error)
        )
        transport = VisaScpiTransport(resource)
        with self.assertRaises(ScpiTransportError) as raised:
            transport.write("CONF")
        self.assertNotIsInstance(raised.exception, ScpiTransportTimeoutError)
        self.assertEqual(raised.exception.operation, "write")
        self.assertEqual(raised.exception.command_summary, "CONF")
        self.assertIsNotNone(raised.exception.original_error)
        self.assertNotIn("-1073807298", str(raised.exception))

    def test_visa_timeout_non_timeout_and_invalid_session_classification(self):
        for failure, is_timeout in (
            (errors.VisaIOError(constants.StatusCode.error_timeout), True),
            (errors.VisaIOError(constants.StatusCode.error_system_error), False),
            (errors.InvalidSession(), False),
        ):
            with self.subTest(failure=type(failure).__name__, is_timeout=is_timeout):
                resource = self.Resource()

                def unsupported(_command, failure=failure):
                    raise failure

                resource.query = unsupported
                transport = VisaScpiTransport(resource)
                with self.assertRaises(ScpiTransportError) as raised:
                    transport.query("MEAS?")
                if is_timeout:
                    self.assertIsInstance(raised.exception, ScpiTransportTimeoutError)
                else:
                    self.assertNotIsInstance(raised.exception, ScpiTransportTimeoutError)
                self.assertIs(raised.exception.original_error, failure)
                self.assertTrue(is_visa_transfer_failure(raised.exception))

    def test_programming_exceptions_with_timeout_text_keep_type_and_chain(self):
        for failure, operation in (
            (RuntimeError("local timeout while decoding"), "write"),
            (RuntimeError("local timeout while decoding"), "query"),
            (ValueError("request timed out before I/O"), "write"),
            (ValueError("request timed out before I/O"), "query"),
        ):
            with self.subTest(error_type=type(failure).__name__, operation=operation):
                resource = self.Resource()

                def fail(_argument, failure=failure):
                    raise failure

                if operation == "write":
                    resource.write = fail
                else:
                    resource.query = fail
                transport = VisaScpiTransport(resource)
                with self.assertRaises(type(failure)) as raised:
                    getattr(transport, operation)("MEAS?")
                self.assertIs(raised.exception, failure)
                self.assertNotIsInstance(raised.exception, ScpiTransportError)
                self.assertIsNone(raised.exception.__cause__)
                self.assertFalse(
                    is_visa_transfer_failure(
                        ScpiTransportError(
                            "context", operation=operation, original_error=failure
                        )
                    )
                )

    def test_generic_os_error_is_left_as_original_error_not_transfer_failure(self):
        for failure, operation in (
            (OSError("backend reported timeout text without typed I/O error"), "query"),
            (FileNotFoundError("local file missing"), "write"),
            (PermissionError("local file denied"), "query"),
        ):
            with self.subTest(error_type=type(failure).__name__, operation=operation):
                resource = self.Resource()

                def fail(_argument, failure=failure):
                    raise failure

                if operation == "write":
                    resource.write = fail
                else:
                    resource.query = fail
                transport = VisaScpiTransport(resource)
                with self.assertRaises(type(failure)) as raised:
                    getattr(transport, operation)("MEAS?")
                self.assertIs(raised.exception, failure)
                self.assertNotIsInstance(raised.exception, ScpiTransportError)
                self.assertFalse(
                    is_visa_transfer_failure(
                        ScpiTransportError(
                            "context", operation=operation, original_error=failure
                        )
                    )
                )

    def test_typed_connection_error_maps_as_non_timeout_resource_failure(self):
        failure = ConnectionResetError("peer reset")
        resource = self.Resource()

        def fail(_command):
            raise failure

        resource.query = fail
        transport = VisaScpiTransport(resource)
        with self.assertRaises(ScpiTransportError) as raised:
            transport.query("MEAS?")
        self.assertNotIsInstance(raised.exception, ScpiTransportTimeoutError)
        self.assertEqual(raised.exception.operation, "query")
        self.assertIs(raised.exception.original_error, failure)
        self.assertTrue(is_visa_transfer_failure(raised.exception))

    def test_recorder_transport_errors_are_not_misclassified_as_link_failures(self):
        for failure, operation in (
            (ScpiTransportError("recorder error", operation="write"), "write"),
            (ScpiTransportTimeoutError("recorder timeout", operation="write"), "write"),
            (ScpiTransportError("recorder error", operation="query"), "query"),
            (ScpiTransportTimeoutError("recorder timeout", operation="query"), "query"),
        ):
            with self.subTest(error_type=type(failure).__name__, operation=operation):
                resource = self.Resource()
                recorder_calls = []

                def recorder(_operation, _command, *rest, failure=failure):
                    recorder_calls.append((_operation, _command, *rest))
                    raise failure

                transport = VisaScpiTransport(resource, recorder=recorder)
                with self.assertRaises(type(failure)) as raised:
                    getattr(transport, operation)("MEAS?")
                self.assertIs(raised.exception, failure)
                self.assertFalse(is_visa_transfer_failure(raised.exception))
                if operation == "write":
                    self.assertEqual(resource.calls, [("write", "MEAS?")])
                else:
                    self.assertEqual(resource.calls, [("query", "MEAS?")])
                self.assertEqual(len(recorder_calls), 1)

    def test_recorder_all_exception_types_are_marked_as_recorder_failures(self):
        for failure_factory, operation in (
            (lambda: RuntimeError("recorder runtime"), "write"),
            (lambda: ValueError("recorder value"), "query"),
            (lambda: OSError("recorder os"), "write"),
            (lambda: TimeoutError("recorder timeout"), "write"),
            (
                lambda: ScpiTransportError("recorder error", operation="write"),
                "write",
            ),
            (
                lambda: ScpiTransportTimeoutError("recorder timeout", operation="query"),
                "query",
            ),
        ):
            with self.subTest(error_type=type(failure_factory()).__name__, operation=operation):
                failure = failure_factory()
                resource = self.Resource()
                recorder_calls = []

                def recorder(_operation, _command, *rest, failure=failure, recorder_calls=recorder_calls):
                    recorder_calls.append((_operation, _command, *rest))
                    raise failure

                transport = VisaScpiTransport(resource, recorder=recorder)
                with self.assertRaises(Exception) as raised:
                    getattr(transport, operation)("MEAS?")
                self.assertIs(raised.exception, failure)
                self.assertTrue(is_scpi_recorder_failure(raised.exception))
                if isinstance(raised.exception, ScpiTransportError):
                    self.assertFalse(is_visa_transfer_failure(raised.exception))
                expected_call = ("write", "MEAS?") if operation == "write" else ("query", "MEAS?")
                self.assertEqual(resource.calls, [expected_call])
                self.assertEqual(len(recorder_calls), 1)

    def test_configure_timeout_generic_os_error_keeps_legacy_transfer_classification(self):
        class _RejectTimeout(self.Resource):
            def __init__(self, failure):
                self.calls = []
                self.response = "OK"
                self.failure = failure

            @property
            def timeout(self):
                return None

            @timeout.setter
            def timeout(self, _value):
                raise self.failure

        for failure in (
            OSError("VISA library timeout configuration OS failure"),
            FileNotFoundError("local backend library missing"),
        ):
            with self.subTest(error_type=type(failure).__name__):
                with self.assertRaises(ScpiTransportError) as raised:
                    VisaScpiTransport(_RejectTimeout(failure))
                self.assertEqual(raised.exception.operation, "configure_timeout")
                self.assertIs(raised.exception.original_error, failure)
                self.assertTrue(is_visa_transfer_failure(raised.exception))

        runtime_failure = RuntimeError("timeout cannot be configured")
        with self.assertRaises(ScpiTransportError) as raised:
            VisaScpiTransport(_RejectTimeout(runtime_failure))
        self.assertEqual(raised.exception.operation, "configure_timeout")
        self.assertIs(raised.exception.original_error, runtime_failure)
        self.assertFalse(is_visa_transfer_failure(raised.exception))

        class _TimeoutSetterFailsAfterInit(self.Resource):
            def __init__(self, failure):
                self.calls = []
                self.response = "OK"
                self.failure = failure
                self.writes = 0

            @property
            def timeout(self):
                return self._timeout

            @timeout.setter
            def timeout(self, value):
                self.writes += 1
                if self.writes > 1:
                    raise self.failure
                self._timeout = value

        close_failure = OSError("timeout setter OS failure")
        resource = _TimeoutSetterFailsAfterInit(close_failure)
        transport = VisaScpiTransport(resource)
        with self.assertRaises(ScpiTransportError) as raised:
            transport.set_timeout_s(2.0)
        self.assertEqual(raised.exception.operation, "configure_timeout")
        self.assertIs(raised.exception.original_error, close_failure)
        self.assertTrue(is_visa_transfer_failure(raised.exception))

    def test_query_response_strip_and_validation_are_outside_resource_translation(self):
        class _StripResponse(str):
            def __new__(cls, value):
                instance = super().__new__(cls, value)
                instance.strip_calls = 0
                instance.strip_failure = None
                return instance

            def strip(self, *args):
                self.strip_calls += 1
                if self.strip_failure is not None:
                    raise self.strip_failure
                return super().strip(*args)

        no_recorder_response = _StripResponse("  OK  ")
        no_recorder_response.strip_failure = AssertionError(
            "response.strip must not run without recorder"
        )
        resource = self.Resource()
        resource.response = no_recorder_response
        transport = VisaScpiTransport(resource)
        returned = transport.query("MEAS?")
        self.assertIs(returned, no_recorder_response)
        self.assertEqual(no_recorder_response.strip_calls, 0)

        strip_failure = TimeoutError("local strip timeout")
        strip_response = _StripResponse("  OK  ")
        strip_response.strip_failure = strip_failure
        resource = self.Resource()
        resource.response = strip_response
        recorder_calls = []
        transport = VisaScpiTransport(
            resource, recorder=lambda *args: recorder_calls.append(args)
        )
        with self.assertRaises(TimeoutError) as raised:
            transport.query("MEAS?")
        self.assertIs(raised.exception, strip_failure)
        self.assertNotIsInstance(raised.exception, ScpiTransportError)
        self.assertFalse(is_scpi_recorder_failure(raised.exception))
        self.assertEqual(strip_response.strip_calls, 1)
        self.assertEqual(recorder_calls, [])

        recorded_response = _StripResponse("  OK  ")
        resource = self.Resource()
        resource.response = recorded_response
        recorder_calls = []
        transport = VisaScpiTransport(
            resource, recorder=lambda *args: recorder_calls.append(args)
        )
        returned = transport.query("MEAS?")
        self.assertIs(returned, recorded_response)
        self.assertEqual(recorded_response.strip_calls, 1)
        self.assertEqual(recorder_calls, [("query", "MEAS?", "OK")])

    def test_legacy_close_timeout_text_classification_and_retry_are_unchanged(self):
        class _StatusCodeTimeout(Exception):
            error_code = constants.StatusCode.error_timeout

        for failure in (
            RuntimeError("close timed out waiting for resource"),
            _StatusCodeTimeout("status code timeout"),
        ):
            with self.subTest(failure=type(failure).__name__):
                resource = self.Resource()
                close_calls = []

                def close(resource=resource, failure=failure, close_calls=close_calls):
                    close_calls.append(1)
                    if len(close_calls) == 1:
                        raise failure
                    resource.calls.append(("close",))

                resource.close = close
                transport = VisaScpiTransport(resource)
                with self.assertRaises(ScpiTransportTimeoutError) as raised:
                    transport.close()
                self.assertEqual(raised.exception.operation, "close")
                self.assertIs(raised.exception.original_error, failure)
                self.assertFalse(transport.closed)
                self.assertEqual(transport.close_count, 1)
                with self.assertRaises(ScpiTransportError):
                    transport.write("AFTER FAILED CLOSE")
                transport.close()
                transport.close()
                self.assertTrue(transport.closed)
                self.assertEqual(transport.close_count, 2)
                self.assertEqual(len(close_calls), 2)

    def test_write_recorder_failure_after_successful_write_is_not_translated_or_retried(self):
        resource = self.Resource()
        recorder_error = RuntimeError("recorder timeout marker")
        recorder_calls = []

        def recorder(operation, command, *rest):
            recorder_calls.append((operation, command, *rest))
            if operation == "write":
                raise recorder_error

        transport = VisaScpiTransport(resource, recorder=recorder)
        with self.assertRaises(RuntimeError) as raised:
            transport.write("CONF")
        self.assertIs(raised.exception, recorder_error)
        self.assertNotIsInstance(raised.exception, ScpiTransportError)
        self.assertEqual(resource.calls, [("write", "CONF")])
        self.assertEqual(recorder_calls, [("write", "CONF")])

    def test_non_text_response_stays_protocol_error_without_recorder_call(self):
        resource = self.Resource()
        resource.response = 1.25
        recorder_calls = []
        transport = VisaScpiTransport(
            resource, recorder=lambda *args: recorder_calls.append(args)
        )
        with self.assertRaises(ScpiTransportError) as raised:
            transport.query("MEAS?")
        self.assertNotIsInstance(raised.exception, ScpiTransportTimeoutError)
        self.assertEqual(raised.exception.operation, "query")
        self.assertIsNone(raised.exception.original_error)
        self.assertEqual(recorder_calls, [])

    def test_close_retries_until_confirmed_then_becomes_idempotent(self):
        for failures in (1, 2):
            with self.subTest(consecutive_failures=failures):
                resource = self.Resource()
                close_calls = []

                def close():
                    close_calls.append(1)
                    if len(close_calls) <= failures:
                        raise RuntimeError("close failed")

                resource.close = close
                transport = VisaScpiTransport(resource)
                for _ in range(failures):
                    with self.assertRaises(ScpiTransportError) as raised:
                        transport.close()
                    self.assertEqual(raised.exception.operation, "close")
                    self.assertFalse(transport.closed)
                    self.assertEqual(transport.close_count, len(close_calls))
                transport.close()
                transport.close()
                self.assertTrue(transport.closed)
                self.assertEqual(transport.close_count, failures + 1)
                self.assertEqual(len(close_calls), failures + 1)

    def test_operations_after_failed_close_are_rejected_without_touching_resource(self):
        resource = self.Resource()
        resource.close = lambda: (_ for _ in ()).throw(RuntimeError("close failed"))
        transport = VisaScpiTransport(resource)
        with self.assertRaises(ScpiTransportError):
            transport.close()
        with self.assertRaises(ScpiTransportError):
            transport.write("AFTER CLOSE")
        with self.assertRaises(ScpiTransportError):
            transport.query("AFTER CLOSE")
        self.assertEqual(resource.calls, [])

    def test_operations_after_close_are_rejected(self):
        resource = self.Resource()
        transport = VisaScpiTransport(resource)
        transport.close()
        with self.assertRaises(ScpiTransportError):
            transport.write("AFTER CLOSE")
        with self.assertRaises(ScpiTransportError):
            transport.query("AFTER CLOSE")

    def test_closed_transport_rejects_timeout_configuration_without_touching_resource(self):
        class Resource(self.Resource):
            def __init__(self):
                self.timeout_writes = 0
                self.calls = []
                self.response = "OK"

            @property
            def timeout(self):
                return self._timeout

            @timeout.setter
            def timeout(self, value):
                self.timeout_writes += 1
                self._timeout = value

        resource = Resource()
        transport = VisaScpiTransport(resource)
        transport.close()
        writes = resource.timeout_writes
        with self.assertRaises(ScpiTransportError):
            transport.set_timeout_s(1.0)
        self.assertEqual(resource.timeout_writes, writes)

    def test_timeout_configuration_failure_is_translated(self):
        class ResourceWithReadOnlyTimeout(self.Resource):
            def __init__(self):
                self.calls = []
                self.response = "OK"

            @property
            def timeout(self):
                return None

            @timeout.setter
            def timeout(self, _value):
                raise RuntimeError("timeout cannot be configured")

        with self.assertRaises(ScpiTransportError) as raised:
            VisaScpiTransport(ResourceWithReadOnlyTimeout())
        self.assertEqual(raised.exception.operation, "configure_timeout")
        self.assertIsNotNone(raised.exception.original_error)

    def test_query_rejects_non_text_resource_response(self):
        resource = self.Resource()
        resource.response = 1.25
        transport = VisaScpiTransport(resource)
        with self.assertRaises(ScpiTransportError):
            transport.query("MEAS?")


if __name__ == "__main__":
    unittest.main()
