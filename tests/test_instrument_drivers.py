import unittest
import math
from unittest.mock import patch

from instrument.drivers import (
    ScpiPowerSupplyDriver,
    SignalGeneratorDriver,
    ScpiSpectrumAnalyzerDriver,
    SpectrumAnalyzerDeviceError,
    SpectrumAnalyzerMeasurementError,
)
from instrument.transport import MockScpiTransport, ScpiTransportError, ScpiTransportTimeoutError
from instrument.ports import PowerSupplyPort, SignalGeneratorPort, SpectrumAnalyzerPort
from instrument.action import (
    ActionContext,
    PowerSupplyActions,
    SignalGeneratorActions,
    SpectrumAnalyzerActions,
)
from instrument.signal_generator_factory import create_signal_generator_driver


class _SpectrumTransport(MockScpiTransport):
    def __init__(self, responses=None, *, continuous=False, **kwargs):
        super().__init__({
            "*OPC?": "+1",
            "CALC:MARK1:TRAC?": "+1",
            "TRAC1:TYPE?": "WRIT",
            "TRAC1:UPD?": "1",
            "SWE:POIN?": "1001",
            "SYST:ERR?": '+0,"No Error"',
            **(responses or {}),
        }, **kwargs)
        self.continuous = continuous

    def query(self, command):
        if command == "INIT:CONT?":
            self.responses[command] = "1" if self.continuous else "0"
        return super().query(command)

    def write(self, command):
        super().write(command)
        if command == "INIT:CONT OFF":
            self.continuous = False
        elif command == "INIT:CONT ON":
            self.continuous = True


class InstrumentDriverTests(unittest.TestCase):
    def test_drivers_implement_the_declared_ports(self):
        self.assertIsInstance(SignalGeneratorDriver(MockScpiTransport()), SignalGeneratorPort)
        self.assertIsInstance(ScpiSpectrumAnalyzerDriver(MockScpiTransport()), SpectrumAnalyzerPort)
        self.assertIsInstance(ScpiPowerSupplyDriver(MockScpiTransport()), PowerSupplyPort)

    def test_signal_generator_formats_units_and_enforces_rf_state(self):
        transport = MockScpiTransport()
        driver = SignalGeneratorDriver(transport)
        driver.connect()
        driver.set_frequency_hz(1e9)
        driver.set_power_dbm(-10.5)
        driver.set_rf_enabled(True)
        self.assertEqual(transport.writes, ["FREQ 1e+09", "POW:LEV -10.5", "OUTP:STAT ON"])
        with self.assertRaises(RuntimeError):
            driver.set_power_dbm(-20)
        driver.set_rf_enabled(False)
        self.assertEqual(transport.writes[-1], "OUTP:STAT OFF")

    def test_signal_generator_rejects_invalid_frequency_before_write(self):
        transport = MockScpiTransport()
        driver = SignalGeneratorDriver(transport)
        driver.connect()
        with self.assertRaises(ValueError):
            driver.set_frequency_hz(0)
        self.assertEqual(transport.writes, [])

        for value in (math.nan, math.inf, -math.inf):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    driver.set_frequency_hz(value)
        self.assertEqual(transport.writes, [])
        with self.assertRaises(RuntimeError):
            driver.set_rf_enabled(True)
        self.assertEqual(transport.writes, [])

    def test_signal_generator_enforces_configured_ranges_before_transport(self):
        transport = MockScpiTransport()
        driver = SignalGeneratorDriver(transport, min_frequency_hz=1e6,
                                       max_frequency_hz=3e9, min_power_dbm=-40,
                                       max_power_dbm=5)
        driver.connect()
        for operation in (lambda: driver.set_frequency_hz(999999),
                          lambda: driver.set_frequency_hz(3e9 + 1),
                          lambda: driver.set_power_dbm(-41),
                          lambda: driver.set_power_dbm(6)):
            with self.assertRaises(ValueError):
                operation()
        self.assertEqual(transport.operations, [])

    def test_signal_generator_rejects_invalid_ranges_at_construction(self):
        for limits in (
            {"min_frequency_hz": 0},
            {"min_frequency_hz": -1},
            {"max_frequency_hz": 0},
            {"max_frequency_hz": -1},
            {"min_frequency_hz": 2e9, "max_frequency_hz": 1e9},
            {"min_power_dbm": 1, "max_power_dbm": 0},
            {"max_power_dbm": math.inf},
        ):
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                SignalGeneratorDriver(MockScpiTransport(), **limits)

    def test_signal_generator_factory_maps_explicit_model_limits(self):
        transport = MockScpiTransport()
        driver = create_signal_generator_driver(
            transport,
            {
                "min_frequency_hz": 1e6,
                "max_frequency_hz": 3e9,
                "min_power_dbm": -40,
                "max_power_dbm": 5,
            },
        )
        self.assertEqual(driver.min_frequency_hz, 1e6)
        self.assertEqual(driver.max_frequency_hz, 3e9)
        self.assertEqual(driver.min_power_dbm, -40)
        self.assertEqual(driver.max_power_dbm, 5)
        self.assertEqual(transport.operations, [])

    def test_signal_generator_public_name(self):
        self.assertEqual(SignalGeneratorDriver.__name__, "SignalGeneratorDriver")

    def test_signal_generator_action_delegates_without_scpi_knowledge(self):
        transport = MockScpiTransport()
        driver = SignalGeneratorDriver(transport)
        actions = SignalGeneratorActions(driver)
        actions.connect()
        actions.set_frequency_hz(2.4e9)
        actions.set_power_dbm(-20)
        actions.set_rf_enabled(False)
        self.assertEqual(transport.writes,
                         ["FREQ 2.4e+09", "POW:LEV -20", "OUTP:STAT OFF"])
        actions.close()
        self.assertTrue(transport.closed)

    def test_spectrum_analyzer_formats_commands_and_parses_peak(self):
        transport = _SpectrumTransport({
            "*OPC?": "+1",
            "CALC:MARK1:Y?": " -23.75\n",
            "CALC:MARK1:X?": "+2.4e+09",
        }, continuous=True)
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(2.4e9)
        driver.set_span_hz(1e6)
        self.assertEqual(driver.measure_peak_power_dbm(), -23.75)
        self.assertEqual(
            transport.writes,
            ["FREQ:CENT 2.4e+09", "FREQ:SPAN 1e+06", "INIT:CONT OFF", "INIT:IMM",
             "CALC:MARK1:MODE POS", "CALC:MARK1:MAX", "INIT:CONT ON"],
        )
        # 每次读数都先同步扫描、再搜峰值、最后确认 marker 落点。
        self.assertEqual(
            transport.operations[6:], [
                ("query", "SWE:POIN?"), ("write", "INIT:CONT OFF"), ("query", "*OPC?"),
                ("write", "INIT:IMM"), ("query", "*OPC?"), ("query", "SYST:ERR?"),
                ("query", "INIT:CONT?"), ("write", "CALC:MARK1:MODE POS"), ("write", "CALC:MARK1:MAX"),
                ("query", "CALC:MARK1:Y?"), ("query", "CALC:MARK1:X?"), ("query", "SYST:ERR?"),
                ("write", "INIT:CONT ON"), ("query", "INIT:CONT?"),
            ],
        )

    def test_spectrum_analyzer_waits_for_sweep_before_reading_each_attempt(self):
        transport = _SpectrumTransport({
            "*OPC?": "+1",
            "CALC:MARK1:Y?": "-1.25",
            "CALC:MARK1:X?": "+1.7e+09",
        })
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1.7e9)
        driver.set_span_hz(10e6)
        self.assertEqual(driver.measure_peak_power_dbm(), -1.25)
        self.assertEqual(transport.queries.count("*OPC?"), 1)
        self.assertEqual(transport.writes.count("CALC:MARK1:MAX"), 1)
        self.assertNotIn("INIT:CONT ON", transport.writes)

    def test_spectrum_analyzer_retries_when_marker_still_on_stale_trace(self):
        """marker 落在旧中心频率：先重试，下一次刷新到当前 span 才采用读数。"""
        class _StaleThenFreshTransport(_SpectrumTransport):
            def __init__(self):
                super().__init__({"*OPC?": "+1"})
                self.readings = ["-88.0", "-1.28"]
                self.markers = ["+1.395e+09", "+1.7e+09"]

            def query(self, command):
                if command == "CALC:MARK1:Y?":
                    self.queries.append(command)
                    return self.readings.pop(0)
                if command == "CALC:MARK1:X?":
                    self.queries.append(command)
                    return self.markers.pop(0)
                return super().query(command)

        transport = _StaleThenFreshTransport()
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1.7e9)
        driver.set_span_hz(10e6)
        self.assertEqual(driver.measure_peak_power_dbm(), -1.28)
        self.assertEqual(transport.writes.count("CALC:MARK1:MAX"), 2)
        self.assertEqual(transport.writes.count("INIT:IMM"), 2)

    def test_spectrum_analyzer_fails_when_trace_never_refreshes(self):
        """连续多次都停在旧轨迹时直接报错，绝不返回噪声地板当损耗。"""
        transport = _SpectrumTransport({
            "*OPC?": "+1",
            "CALC:MARK1:Y?": "-90.0",
            "CALC:MARK1:X?": "+1.395e+09",
        })
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1.7e9)
        driver.set_span_hz(10e6)
        with self.assertRaisesRegex(SpectrumAnalyzerMeasurementError, "轨迹"):
            driver.measure_peak_power_dbm()
        self.assertEqual(transport.writes.count("CALC:MARK1:MAX"), 3)

    def test_spectrum_analyzer_supports_optional_bandwidth_configuration(self):
        transport = _SpectrumTransport({
            "*OPC?": "+1",
            "CALC:MARK1:Y?": "-12.5",
            "CALC:MARK1:X?": "+2.4e+09",
        })
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(2.4e9)
        driver.set_span_hz(1e6)
        driver.set_resolution_bandwidth_hz(10e3)
        driver.set_video_bandwidth_hz(30e3)
        self.assertEqual(driver.measure_peak_power_dbm(), -12.5)
        self.assertEqual(transport.writes, [
            "FREQ:CENT 2.4e+09", "FREQ:SPAN 1e+06", "BAND:RES 10000",
            "BAND:VID 30000", "INIT:IMM", "CALC:MARK1:MODE POS", "CALC:MARK1:MAX",
        ])

    def test_spectrum_analyzer_action_delegates_without_scpi_knowledge(self):
        transport = _SpectrumTransport({
            "*OPC?": "+1",
            "CALC:MARK1:Y?": "-8",
            "CALC:MARK1:X?": "+1e+09",
        })
        actions = SpectrumAnalyzerActions(ScpiSpectrumAnalyzerDriver(transport))
        actions.connect()
        actions.set_center_frequency_hz(1e9)
        actions.set_span_hz(1000)
        self.assertEqual(actions.measure_peak_power_dbm(), -8.0)
        actions.close()
        self.assertTrue(transport.closed)

    def test_spectrum_analyzer_rejects_bad_reading_and_unconfigured_measurement(self):
        transport = _SpectrumTransport({"CALC:MARK1:Y?": "not-a-number"})
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        with self.assertRaises(RuntimeError):
            driver.measure_peak_power_dbm()
        driver.set_center_frequency_hz(1e9)
        driver.set_span_hz(1000)
        with self.assertRaisesRegex(ValueError, "非数字"):
            driver.measure_peak_power_dbm()

    def test_spectrum_analyzer_rejects_empty_reading(self):
        transport = _SpectrumTransport({"CALC:MARK1:Y?": "  \n"})
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1e9)
        driver.set_span_hz(1000)
        with self.assertRaises(SpectrumAnalyzerMeasurementError):
            driver.measure_peak_power_dbm()

    def test_spectrum_analyzer_rejects_invalid_config_before_write(self):
        transport = MockScpiTransport()
        driver = ScpiSpectrumAnalyzerDriver(transport, max_span_hz=1e6)
        driver.connect()
        with self.assertRaises(ValueError):
            driver.set_span_hz(1e6 + 1)
        self.assertEqual(transport.writes, [])

    def test_spectrum_analyzer_normalizes_and_validates_limit_types(self):
        driver = ScpiSpectrumAnalyzerDriver(MockScpiTransport(), min_span_hz="1000")
        self.assertEqual(driver._range_limits["span_hz"], (1000.0, None))
        for value in (object(), [], math.nan, math.inf, 0):
            with self.subTest(value=value), self.assertRaises(ValueError):
                ScpiSpectrumAnalyzerDriver(MockScpiTransport(), min_span_hz=value)

    def test_spectrum_analyzer_preserves_state_after_configuration_write_failure(self):
        transport = MockScpiTransport(fail_on_write="FREQ:SPAN 1000")
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1e9)
        with self.assertRaises(ScpiTransportError):
            driver.set_span_hz(1000)
        with self.assertRaises(SpectrumAnalyzerMeasurementError):
            driver.measure_peak_power_dbm()

    def test_spectrum_analyzer_preserves_transport_timeout_errors(self):
        transport = _SpectrumTransport(
            {"*OPC?": "+1", "CALC:MARK1:Y?": "-10"},
            timeout_on_query="CALC:MARK1:Y?",
            continuous=True,
        )
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1e9)
        driver.set_span_hz(1000)
        with self.assertRaises(ScpiTransportTimeoutError):
            driver.measure_peak_power_dbm()
        self.assertTrue(transport.continuous)

    def test_spectrum_analyzer_preserves_sweep_sync_timeout(self):
        transport = _SpectrumTransport(
            {"*OPC?": "+1", "CALC:MARK1:Y?": "-10"},
            timeout_on_query="*OPC?",
        )
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1e9)
        driver.set_span_hz(1000)
        with self.assertRaises(ScpiTransportTimeoutError):
            driver.measure_peak_power_dbm()

    def test_spectrum_analyzer_rejects_non_numeric_and_non_finite_readings(self):
        for response in ("nan", "inf", "-inf"):
            with self.subTest(response=response):
                transport = _SpectrumTransport({"CALC:MARK1:Y?": response})
                driver = ScpiSpectrumAnalyzerDriver(transport)
                driver.connect()
                driver.set_center_frequency_hz(1e9)
                driver.set_span_hz(1000)
                with self.assertRaises(SpectrumAnalyzerMeasurementError):
                    driver.measure_peak_power_dbm()

    def test_spectrum_analyzer_rejects_invalid_marker_frequency(self):
        for response in ("nan", "inf", "  "):
            with self.subTest(response=response):
                transport = _SpectrumTransport({
                    "*OPC?": "+1",
                    "CALC:MARK1:Y?": "-10",
                    "CALC:MARK1:X?": response,
                })
                driver = ScpiSpectrumAnalyzerDriver(transport)
                driver.connect()
                driver.set_center_frequency_hz(1e9)
                driver.set_span_hz(1000)
                with self.assertRaises(SpectrumAnalyzerMeasurementError):
                    driver.measure_peak_power_dbm()

    def test_spectrum_analyzer_converts_scpi_device_errors(self):
        transport = _SpectrumTransport({
            "*OPC?": "+1",
            "CALC:MARK1:Y?": '-200,"Execution error"',
        })
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1e9)
        driver.set_span_hz(1000)
        with self.assertRaisesRegex(SpectrumAnalyzerDeviceError, "-200"):
            driver.measure_peak_power_dbm()

    def test_spectrum_analyzer_requires_center_frequency_and_bandwidth(self):
        transport = _SpectrumTransport({
            "*OPC?": "+1",
            "CALC:MARK1:Y?": "-10",
            "CALC:MARK1:X?": "+1e+09",
        })
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_span_hz(1000)
        with self.assertRaises(RuntimeError):
            driver.measure_peak_power_dbm()
        driver.set_center_frequency_hz(1e9)
        self.assertEqual(driver.measure_peak_power_dbm(), -10.0)

    def test_driver_preserves_query_failures_from_transport(self):
        transport = MockScpiTransport()
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1e9)
        driver.set_span_hz(1000)
        with self.assertRaisesRegex(ScpiTransportError, "未配置 SCPI 查询响应"):
            driver.measure_peak_power_dbm()

    def test_spectrum_analyzer_needs_a_new_trigger_for_same_frequency_and_overlapping_spans(self):
        class _SweepTransport(_SpectrumTransport):
            def __init__(self):
                super().__init__(continuous=True)
                self.known_signal = (1.7e9, -25.0)
                self.completed_trace = (1.7e9, -99.0)
                self.armed = False

            def write(self, command):
                super().write(command)
                if command == "INIT:IMM":
                    if self.continuous:
                        raise AssertionError("单次采集前必须退出连续扫描")
                    self.armed = True

            def query(self, command):
                if command == "*OPC?" and self.armed:
                    self.completed_trace = self.known_signal
                    self.armed = False
                self.responses["CALC:MARK1:X?"] = str(self.completed_trace[0])
                self.responses["CALC:MARK1:Y?"] = str(self.completed_trace[1])
                return super().query(command)

        transport = _SweepTransport()
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_span_hz(10e6)
        for frequency, power in ((1.7e9, -25.0), (1.7e9, -6.0), (1.701e9, -11.0)):
            with self.subTest(frequency=frequency, power=power):
                transport.known_signal = (frequency, power)
                driver.set_center_frequency_hz(frequency)
                self.assertEqual(driver.measure_peak_power_dbm(), power)
                self.assertTrue(transport.continuous)
        self.assertEqual(transport.writes.count("INIT:IMM"), 3)

    def test_spectrum_analyzer_refuses_held_averaged_or_frozen_trace(self):
        for options in ({"TRAC1:TYPE?": "MAXH"}, {"TRAC1:TYPE?": "AVER"}, {"TRAC1:UPD?": "0"}):
            with self.subTest(options=options):
                transport = _SpectrumTransport(options, continuous=True)
                driver = ScpiSpectrumAnalyzerDriver(transport)
                driver.connect()
                driver.set_center_frequency_hz(1e9)
                driver.set_span_hz(1000)
                with self.assertRaisesRegex(SpectrumAnalyzerMeasurementError, "逐扫刷新"):
                    driver.measure_peak_power_dbm()
                self.assertNotIn("INIT:IMM", transport.writes)
                self.assertTrue(transport.continuous)

    def test_spectrum_analyzer_rejects_false_opc_and_restores_mode(self):
        class _InvalidSweepCompletionTransport(_SpectrumTransport):
            def query(self, command):
                if command == "*OPC?" and self.writes[-1] != "INIT:IMM":
                    return "1"
                return super().query(command)

        for response in ("", "0", "complete", '-113,"Undefined header"'):
            with self.subTest(response=response):
                transport = _InvalidSweepCompletionTransport({"*OPC?": response}, continuous=True)
                driver = ScpiSpectrumAnalyzerDriver(transport)
                driver.connect()
                driver.set_center_frequency_hz(1e9)
                driver.set_span_hz(1000)
                with self.assertRaises(SpectrumAnalyzerMeasurementError):
                    driver.measure_peak_power_dbm()
                self.assertIn("INIT:IMM", transport.writes)
                self.assertNotIn("CALC:MARK1:MAX", transport.writes)
                self.assertTrue(transport.continuous)

    def test_spectrum_analyzer_rejects_trigger_error_even_after_opc(self):
        transport = _SpectrumTransport({"SYST:ERR?": '-221,"Settings conflict"'})
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1e9)
        driver.set_span_hz(1000)
        with self.assertRaisesRegex(SpectrumAnalyzerDeviceError, "-221"):
            driver.measure_peak_power_dbm()
        self.assertNotIn("CALC:MARK1:MAX", transport.writes)

    def test_spectrum_analyzer_narrow_span_does_not_allow_a_fixed_100_khz_margin(self):
        transport = _SpectrumTransport({
            "CALC:MARK1:X?": "1000050000", "CALC:MARK1:Y?": "-100",
        })
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1e9)
        driver.set_span_hz(1000)
        with self.assertRaisesRegex(SpectrumAnalyzerMeasurementError, "范围"):
            driver.measure_peak_power_dbm()
        transport.responses["CALC:MARK1:X?"] = "1000000000"
        self.assertEqual(driver.measure_peak_power_dbm(), -100.0)

    def test_spectrum_analyzer_attempts_share_the_deadline_and_restore_has_own_budget(self):
        clock = [0.0]

        class _SlowSweepTransport(_SpectrumTransport):
            def query(self, command):
                if command == "*OPC?" and self.writes[-1] == "INIT:IMM":
                    clock[0] += 0.6
                return super().query(command)

        transport = _SlowSweepTransport({
            "CALC:MARK1:X?": "1.3e9", "CALC:MARK1:Y?": "-5",
        }, continuous=True)
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1e9)
        driver.set_span_hz(1000)
        with patch("instrument.drivers.spectrum_analyzer.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaises(ScpiTransportTimeoutError):
                driver.measure_peak_power_dbm(timeout_s=1)
        self.assertEqual(transport.writes.count("INIT:IMM"), 2)
        self.assertEqual(transport.writes[-1], "INIT:CONT ON")
        self.assertTrue(transport.continuous)

    def test_spectrum_analyzer_restore_failure_does_not_return_a_result(self):
        transport = _SpectrumTransport({
            "CALC:MARK1:X?": "1e9", "CALC:MARK1:Y?": "-5",
        }, continuous=True, fail_on_write="INIT:CONT ON")
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1e9)
        driver.set_span_hz(1000)
        with self.assertRaisesRegex(ScpiTransportError, "INIT:CONT ON"):
            driver.measure_peak_power_dbm()

    def test_spectrum_analyzer_raw_failure_after_off_restores_and_reads_back_mode(self):
        failure = RuntimeError("local timeout decoding failure")

        class _RawFailureTransport(_SpectrumTransport):
            def query(self, command):
                if command == "CALC:MARK1:Y?" and not self.continuous:
                    self.operations.append(("query", command))
                    raise failure
                return super().query(command)

        transport = _RawFailureTransport({
            "CALC:MARK1:X?": "1e9", "CALC:MARK1:Y?": "-5",
        }, continuous=True)
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1e9)
        driver.set_span_hz(1000)

        with self.assertRaises(RuntimeError) as raised:
            driver.measure_peak_power_dbm()

        self.assertIs(raised.exception, failure)
        self.assertTrue(transport.continuous)
        self.assertEqual(transport.writes[-1], "INIT:CONT ON")
        self.assertEqual(transport.writes.count("INIT:IMM"), 1)
        on_index = max(
            index for index, item in enumerate(transport.operations)
            if item == ("write", "INIT:CONT ON")
        )
        self.assertIn(("query", "INIT:CONT?"), transport.operations[on_index + 1:])

    def test_spectrum_analyzer_dual_failure_keeps_primary_and_records_restore_note(self):
        primary = RuntimeError("primary local timeout decode")
        restore_failure = ValueError("restore write rejected locally")

        class _DualFailureTransport(_SpectrumTransport):
            def query(self, command):
                if command == "CALC:MARK1:Y?" and not self.continuous:
                    self.operations.append(("query", command))
                    raise primary
                return super().query(command)

            def write(self, command):
                if command == "INIT:CONT ON":
                    self.operations.append(("write", command))
                    raise restore_failure
                return super().write(command)

        transport = _DualFailureTransport({
            "CALC:MARK1:X?": "1e9", "CALC:MARK1:Y?": "-5",
        }, continuous=True)
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1e9)
        driver.set_span_hz(1000)

        with self.assertRaises(RuntimeError) as raised:
            driver.measure_peak_power_dbm()

        self.assertIs(raised.exception, primary)
        notes = "\n".join(getattr(raised.exception, "__notes__", ()))
        self.assertIn("扫描模式恢复失败", notes)
        self.assertIn(str(restore_failure), notes)
        self.assertEqual(transport.writes.count("INIT:IMM"), 1)
        self.assertFalse(transport.continuous)

    def test_spectrum_analyzer_restore_readback_mismatch_is_secondary_to_primary(self):
        primary = RuntimeError("primary timeout during trace decode")

        class _ReadbackFailureTransport(_SpectrumTransport):
            def query(self, command):
                if command == "CALC:MARK1:Y?" and not self.continuous:
                    self.operations.append(("query", command))
                    raise primary
                if (
                    command == "INIT:CONT?"
                    and self.writes
                    and self.writes[-1] == "INIT:CONT ON"
                ):
                    self.operations.append(("query", command))
                    return "0"
                return super().query(command)

        transport = _ReadbackFailureTransport({
            "CALC:MARK1:X?": "1e9", "CALC:MARK1:Y?": "-5",
        }, continuous=True)
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1e9)
        driver.set_span_hz(1000)

        with self.assertRaises(RuntimeError) as raised:
            driver.measure_peak_power_dbm()

        self.assertIs(raised.exception, primary)
        notes = "\n".join(getattr(raised.exception, "__notes__", ()))
        self.assertIn("扫描模式恢复失败", notes)
        self.assertIn("未恢复原扫描模式", notes)
        self.assertEqual(transport.writes.count("INIT:IMM"), 1)

    def test_spectrum_analyzer_custom_restore_exception_keeps_primary_chain_and_secondary(self):
        class _PrimaryRuntime(RuntimeError):
            pass

        class _CustomRestoreFailure(Exception):
            pass

        cause = LookupError("decode root cause")
        primary = _PrimaryRuntime("primary raw failure")
        primary.__cause__ = cause
        restore_failure = _CustomRestoreFailure("custom restore failure")

        class _CustomFailureTransport(_SpectrumTransport):
            def query(self, command):
                if command == "CALC:MARK1:Y?" and not self.continuous:
                    self.operations.append(("query", command))
                    raise primary
                return super().query(command)

            def write(self, command):
                if command == "INIT:CONT ON":
                    self.operations.append(("write", command))
                    raise restore_failure
                return super().write(command)

        transport = _CustomFailureTransport({
            "CALC:MARK1:X?": "1e9", "CALC:MARK1:Y?": "-5",
        }, continuous=True)
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1e9)
        driver.set_span_hz(1000)

        with self.assertRaises(_PrimaryRuntime) as raised:
            driver.measure_peak_power_dbm()

        self.assertIs(raised.exception, primary)
        self.assertIs(raised.exception.__cause__, cause)
        self.assertIs(getattr(raised.exception, "sweep_restore_error", None), restore_failure)
        notes = "\n".join(getattr(raised.exception, "__notes__", ()))
        self.assertIn("扫描模式恢复失败", notes)
        self.assertIn(str(restore_failure), notes)
        self.assertEqual(transport.writes.count("INIT:IMM"), 1)

    def test_spectrum_analyzer_base_exception_is_not_restored_or_annotated(self):
        for interruption_type in (KeyboardInterrupt, SystemExit):
            with self.subTest(interruption=interruption_type.__name__):
                interruption = interruption_type("process exit")
                restore_failure = RuntimeError("restore must not run")

                class _InterruptTransport(_SpectrumTransport):
                    def query(self, command):
                        if command == "CALC:MARK1:Y?" and not self.continuous:
                            self.operations.append(("query", command))
                            raise interruption
                        return super().query(command)

                    def write(self, command):
                        if command == "INIT:CONT ON":
                            self.operations.append(("write", command))
                            raise restore_failure
                        return super().write(command)

                transport = _InterruptTransport({
                    "CALC:MARK1:X?": "1e9", "CALC:MARK1:Y?": "-5",
                }, continuous=True)
                driver = ScpiSpectrumAnalyzerDriver(transport)
                driver.connect()
                driver.set_center_frequency_hz(1e9)
                driver.set_span_hz(1000)

                with self.assertRaises(interruption_type) as raised:
                    driver.measure_peak_power_dbm()

                self.assertIs(raised.exception, interruption)
                self.assertEqual(getattr(raised.exception, "__notes__", []), [])
                self.assertFalse(hasattr(raised.exception, "sweep_restore_error"))
                self.assertNotIn("INIT:CONT ON", transport.writes)

    def test_spectrum_analyzer_restore_only_failure_is_not_attached_to_callers_exception(self):
        class _CustomRestoreFailure(Exception):
            pass

        restore_failure = _CustomRestoreFailure("restore only failed")

        class _RestoreOnlyTransport(_SpectrumTransport):
            def write(self, command):
                if command == "INIT:CONT ON":
                    self.operations.append(("write", command))
                    raise restore_failure
                return super().write(command)

        transport = _RestoreOnlyTransport({
            "CALC:MARK1:X?": "1e9", "CALC:MARK1:Y?": "-5",
        }, continuous=True)
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1e9)
        driver.set_span_hz(1000)
        caller_error = RuntimeError("caller active exception")

        try:
            raise caller_error
        except RuntimeError:
            with self.assertRaises(_CustomRestoreFailure) as raised:
                driver.measure_peak_power_dbm()

        self.assertIs(raised.exception, restore_failure)
        self.assertEqual(getattr(caller_error, "__notes__", []), [])
        self.assertFalse(hasattr(caller_error, "sweep_restore_error"))

    def test_spectrum_analyzer_restore_only_raw_failure_propagates_without_value(self):
        restore_failure = ValueError("restore rejected locally")

        class _RestoreRejectTransport(_SpectrumTransport):
            def write(self, command):
                if command == "INIT:CONT ON":
                    self.operations.append(("write", command))
                    raise restore_failure
                return super().write(command)

        transport = _RestoreRejectTransport({
            "CALC:MARK1:X?": "1e9", "CALC:MARK1:Y?": "-5",
        }, continuous=True)
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        driver.set_center_frequency_hz(1e9)
        driver.set_span_hz(1000)

        with self.assertRaises(ValueError) as raised:
            driver.measure_peak_power_dbm()

        self.assertIs(raised.exception, restore_failure)
        self.assertEqual(transport.writes.count("INIT:IMM"), 1)
        self.assertFalse(transport.continuous)

    def test_power_supply_formats_channel_commands_and_parses_readings(self):
        transport = MockScpiTransport({":MEASure:VOLTage? CH1": "12.50", ":MEASure:CURRent? CH1": "0.125"})
        driver = ScpiPowerSupplyDriver(transport)
        driver.connect()
        driver.set_voltage_v("CH1", 12.5)
        driver.set_current_limit_a("CH1", 0.2)
        driver.set_output_enabled("CH1", True)
        self.assertEqual(driver.read_voltage_v("CH1"), 12.5)
        self.assertEqual(driver.read_current_a("CH1"), 0.125)
        self.assertEqual(transport.writes, [":SOURce1:VOLTage 12.5", ":SOURce1:CURRent 0.2", ":OUTPut CH1,ON"])

    def test_power_supply_rejects_invalid_values_before_write(self):
        transport = MockScpiTransport()
        driver = ScpiPowerSupplyDriver(transport)
        driver.connect()
        with self.assertRaises(ValueError):
            driver.set_current_limit_a("CH1", -0.1)
        with self.assertRaises(ValueError):
            driver.set_voltage_v("", 1)
        self.assertEqual(transport.writes, [])

        for value in (math.nan, math.inf, -math.inf):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    driver.set_current_limit_a("CH1", value)
        self.assertEqual(transport.writes, [])

    def test_power_supply_does_not_change_voltage_while_output_is_on(self):
        transport = MockScpiTransport()
        driver = ScpiPowerSupplyDriver(transport)
        driver.connect()
        driver.set_output_enabled("CH1", True)
        with self.assertRaises(RuntimeError):
            driver.set_voltage("CH1", 12.0)
        self.assertEqual(transport.writes, [":OUTPut CH1,ON"])

    def test_power_supply_configures_protection_and_keeps_channels_independent(self):
        transport = MockScpiTransport({
            ":MEASure:VOLTage? CH2": "28.0",
            ":MEASure:CURRent? CH1": "0.250",
        })
        driver = ScpiPowerSupplyDriver(transport)
        driver.connect()
        driver.set_voltage_protection_state("CH1", True)
        driver.set_current_protection_state("CH1", False)
        driver.set_voltage_protection("CH1", 3.3)
        driver.set_current_protection("CH1", 0.25)
        driver.set_voltage_v("CH1", 2.8)
        driver.set_current_limit_a("CH2", 1.0)
        driver.set_output_enabled("CH1", False)
        driver.set_output_enabled("CH2", False)
        self.assertEqual(driver.read_voltage_v("CH2"), 28.0)
        self.assertEqual(driver.read_current_a("CH1"), 0.25)
        self.assertEqual(transport.writes, [
            ":SOURce1:VOLTage:PROTection:STATe ON",
            ":SOURce1:CURRent:PROTection:STATe OFF",
            ":SOURce1:VOLTage:PROTection 3.3",
            ":SOURce1:CURRent:PROTection 0.25",
            ":SOURce1:VOLTage 2.8",
            ":SOURce2:CURRent 1",
            ":OUTPut CH1,OFF",
            ":OUTPut CH2,OFF",
        ])

    def test_power_supply_rejects_invalid_channel_before_transport(self):
        transport = MockScpiTransport()
        driver = ScpiPowerSupplyDriver(transport)
        driver.connect()
        for operation in (
            lambda: driver.set_voltage_v("gate", 1),
            lambda: driver.set_current_limit_a("CH0", 1),
            lambda: driver.set_output_enabled("ch1", False),
            lambda: driver.set_output_enabled("CH 1", False),
            lambda: driver.set_output_enabled("CH001", False),
            lambda: driver.set_output_enabled("CHx", False),
            lambda: driver.read_voltage_v(""),
        ):
            with self.assertRaises(ValueError):
                operation()
        self.assertEqual(transport.writes, [])
        self.assertEqual(transport.queries, [])

    def test_power_supply_rejects_negative_readback(self):
        transport = MockScpiTransport({
            ":MEASure:VOLTage? CH1": "-0.1",
            ":MEASure:CURRent? CH2": "-0.01",
        })
        driver = ScpiPowerSupplyDriver(transport)
        driver.connect()
        with self.assertRaisesRegex(ValueError, "负的 voltage_v"):
            driver.read_voltage_v("CH1")
        with self.assertRaisesRegex(ValueError, "负的 current_a"):
            driver.read_current_a("CH2")

    def test_power_supply_repeated_output_off_is_safe(self):
        transport = MockScpiTransport()
        driver = ScpiPowerSupplyDriver(transport)
        driver.connect()
        driver.set_output_enabled("CH1", False)
        driver.set_output_enabled("CH1", False)
        self.assertEqual(transport.writes, [":OUTPut CH1,OFF", ":OUTPut CH1,OFF"])

    def test_power_supply_action_delegates_without_scpi_knowledge(self):
        transport = MockScpiTransport({":MEASure:VOLTage? CH1": "5.0"})
        actions = PowerSupplyActions(ScpiPowerSupplyDriver(transport), channel="CH1")
        actions.connect()
        actions.set_voltage_v(5)
        actions.set_voltage_protection_state(True)
        actions.set_current_protection(0.5)
        actions.set_output_enabled(False)
        self.assertEqual(actions.read_voltage_v(), 5.0)
        actions.close()
        actions.close()
        self.assertEqual(transport.close_count, 1)

    def test_action_logger_receives_context_and_failure_without_swallowing_it(self):
        transport = MockScpiTransport(fail_on_write="FREQ 1e+09")
        events = []
        context = ActionContext(instrument_id="sg-1", measurement_id="measurement-7")
        actions = SignalGeneratorActions(
            SignalGeneratorDriver(transport), context=context,
            logger=lambda name, ctx, values, error: events.append((name, ctx, values, error)),
        )
        actions.connect()
        with self.assertRaises(ScpiTransportError):
            actions.set_frequency_hz(1e9)
        self.assertEqual(events[0], ("connect", context, {"timeout_s": 10.0}, None))
        self.assertEqual(events[1][0:3], ("set_frequency_hz", context, {"timeout_s": 5.0, "frequency_hz": 1e9}))
        self.assertIsInstance(events[1][3], ScpiTransportError)

    def test_action_logger_failure_never_masks_driver_result(self):
        transport = MockScpiTransport()
        actions = SignalGeneratorActions(
            SignalGeneratorDriver(transport),
            logger=lambda *_args: (_ for _ in ()).throw(RuntimeError("logger failed")),
        )
        actions.connect()
        actions.set_frequency_hz(1e9)
        self.assertEqual(transport.writes, ["FREQ 1e+09"])

    def test_power_supply_action_binds_channel_and_context(self):
        transport = MockScpiTransport()
        context = ActionContext(instrument_id="psu-a")
        actions = PowerSupplyActions(ScpiPowerSupplyDriver(transport), channel="CH2", context=context)
        self.assertEqual(actions.context.channel_id, "CH2")
        actions.connect()
        actions.set_voltage_v(5.0)
        self.assertEqual(transport.writes, [":SOURce2:VOLTage 5"])
        with self.assertRaises(ValueError):
            PowerSupplyActions(ScpiPowerSupplyDriver(MockScpiTransport()), channel="CH1",
                               context=ActionContext(channel_id="CH2"))

    def test_spectrum_analyzer_basic_action_does_not_require_optional_bandwidth(self):
        class BasicAnalyzer:
            def connect(self, *, timeout_s=10.0): pass
            def set_center_frequency_hz(self, value, *, timeout_s=5.0): pass
            def set_span_hz(self, value, *, timeout_s=5.0): pass
            def measure_peak_power_dbm(self, *, timeout_s=10.0): return -1.0
            def close(self, *, timeout_s=5.0): pass

        actions = SpectrumAnalyzerActions(BasicAnalyzer())
        actions.connect()
        self.assertEqual(actions.measure_peak_power_dbm(), -1.0)
        with self.assertRaises(NotImplementedError):
            actions.set_resolution_bandwidth_hz(1000)

    def test_instrument_package_exports_all_action_entry_points(self):
        import instrument

        self.assertIs(instrument.SignalGeneratorActions, SignalGeneratorActions)
        self.assertIs(instrument.SpectrumAnalyzerActions, SpectrumAnalyzerActions)
        self.assertIs(instrument.PowerSupplyActions, PowerSupplyActions)

    def test_signal_generator_close_turns_rf_off_before_closing_transport(self):
        transport = MockScpiTransport()
        driver = SignalGeneratorDriver(transport)
        driver.connect()
        driver.set_frequency_hz(1e9)
        driver.set_rf_enabled(True)
        driver.close()
        self.assertEqual(transport.writes[-1], "OUTP:STAT OFF")
        self.assertTrue(transport.closed)
        self.assertFalse(driver.rf_enabled)

    def test_signal_generator_keeps_transport_open_when_rf_off_fails(self):
        transport = MockScpiTransport(fail_on_write="OUTP:STAT OFF")
        driver = SignalGeneratorDriver(transport)
        driver.connect()
        driver.set_frequency_hz(1e9)
        driver.set_rf_enabled(True)
        with self.assertRaises(RuntimeError):
            driver.close()
        self.assertFalse(transport.closed)
        self.assertTrue(driver.connected)
        self.assertTrue(driver.rf_enabled)
        transport.fail_on_write = None
        driver.close()
        self.assertTrue(transport.closed)

    def test_transport_close_failure_is_retryable_for_base_and_signal_generator_drivers(self):
        for driver_type in (ScpiPowerSupplyDriver, SignalGeneratorDriver):
            with self.subTest(driver=driver_type.__name__):
                transport = MockScpiTransport(fail_on_close=RuntimeError("close failed"))
                driver = driver_type(transport)
                driver.connect()
                for _ in range(2):
                    with self.assertRaises(ScpiTransportError):
                        driver.close()
                    self.assertFalse(driver.closed)
                    self.assertFalse(driver.connected)
                    self.assertFalse(transport.closed)
                    with self.assertRaises(RuntimeError):
                        driver._require_connected()
                transport.fail_on_close = None
                driver.close()
                driver.close()
                self.assertTrue(driver.closed)
                self.assertFalse(driver.connected)
                self.assertTrue(transport.closed)
                self.assertEqual(transport.close_count, 3)
                with patch.object(transport, "set_timeout_s") as set_timeout:
                    with self.assertRaises(RuntimeError):
                        driver.connect()
                    set_timeout.assert_not_called()

    def test_operation_timeout_is_applied_to_transport(self):
        transport = MockScpiTransport()
        driver = SignalGeneratorDriver(transport)
        driver.connect(timeout_s=2.5)
        self.assertEqual(transport.timeout_s, 2.5)
        driver.set_frequency_hz(1e9, timeout_s=1.25)
        self.assertEqual(transport.timeout_s, 1.25)

    def test_query_timeout_is_preserved_and_close_is_idempotent(self):
        transport = MockScpiTransport(timeout_on_query=":MEASure:VOLTage? CH1")
        driver = ScpiPowerSupplyDriver(transport)
        driver.connect()
        with self.assertRaises(ScpiTransportTimeoutError):
            driver.read_voltage_v("CH1")
        driver.close()
        driver.close()
        self.assertEqual(transport.close_count, 1)
        with self.assertRaises(RuntimeError):
            driver.set_output_enabled("CH1", False)


if __name__ == "__main__":
    unittest.main()
