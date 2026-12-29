import unittest

from instrument.drivers import (
    ScpiPowerSupplyDriver,
    ScpiSpectrumAnalyzerDriver,
    SignalGeneratorDriver,
)
from instrument.ports import InstrumentState
from instrument.measurement_adapter import PortMeasurementAdapter
from instrument.session import ManagedInstrumentSession
from instrument.transport import VisaScpiTransport


class _Resource:
    def __init__(self, *, fail_close=False, name="resource", events=None):
        self.timeout = None
        self.close_calls = 0
        self.fail_close = fail_close
        self.name = name
        self.events = events

    def write(self, command):
        if self.events is not None:
            self.events.append((self.name, "write", command))

    def query(self, command):
        if self.events is not None:
            self.events.append((self.name, "query", command))
        if command.startswith("OUTP?") or command == "OUTP:STAT?":
            return "0"
        return "OK"

    def close(self):
        self.close_calls += 1
        if self.events is not None:
            self.events.append((self.name, "close"))
        if self.fail_close:
            raise RuntimeError("VISA close failed")


class InstrumentCloseRetryTests(unittest.TestCase):
    def test_session_retry_reaches_visa_and_does_not_reclose_successful_devices(self):
        resources = [_Resource(fail_close=True), _Resource(), _Resource()]
        drivers = [
            SignalGeneratorDriver(VisaScpiTransport(resources[0])),
            ScpiSpectrumAnalyzerDriver(VisaScpiTransport(resources[1])),
            ScpiPowerSupplyDriver(VisaScpiTransport(resources[2])),
        ]
        session = ManagedInstrumentSession(*drivers)
        session.validate()
        session.connect()
        session.prepare(frequency_hz=1e9, bandwidth_hz=1e6)

        with self.assertRaisesRegex(RuntimeError, "cleanup failed"):
            session.close()

        self.assertEqual(session.state, InstrumentState.STOPPING)
        self.assertEqual([resource.close_calls for resource in resources], [1, 1, 1])
        self.assertIn(drivers[0], session._attempted)
        self.assertIn(drivers[0], session._connected)
        self.assertNotIn(drivers[1], session._attempted)
        self.assertNotIn(drivers[2], session._attempted)
        self.assertFalse(drivers[0].closed)
        self.assertFalse(drivers[0].connected)

        resources[0].fail_close = False
        session.close()
        session.close()

        self.assertEqual(session.state, InstrumentState.CLEANED)
        self.assertEqual([resource.close_calls for resource in resources], [2, 1, 1])
        self.assertTrue(all(driver.closed for driver in drivers))
        self.assertEqual(session._attempted, [])
        self.assertEqual(session._connected, [])

    def test_adapter_retry_reaches_failed_resource_without_stale_rf_error(self):
        resources = [_Resource(fail_close=True), _Resource(), _Resource()]
        drivers = [
            SignalGeneratorDriver(VisaScpiTransport(resources[0])),
            ScpiSpectrumAnalyzerDriver(VisaScpiTransport(resources[1])),
            ScpiPowerSupplyDriver(VisaScpiTransport(resources[2])),
        ]
        session = ManagedInstrumentSession(*drivers)
        adapter = PortMeasurementAdapter(session)
        session.validate()
        session.connect()
        session.prepare(frequency_hz=1e9, bandwidth_hz=1e6)

        self.assertTrue(session.requires_rf_shutdown_on_close())
        self.assertTrue(adapter.close_all(close_rf=True))
        self.assertEqual([resource.close_calls for resource in resources], [1, 1, 1])
        self.assertFalse(session.requires_rf_shutdown_on_close())

        resources[0].fail_close = False
        self.assertFalse(session.requires_rf_shutdown_on_close())
        self.assertEqual(adapter.close_all(close_rf=True), [])
        self.assertEqual(adapter.close_all(close_rf=True), [])
        self.assertEqual([resource.close_calls for resource in resources], [2, 1, 1])
        self.assertIs(session.state, InstrumentState.CLEANED)

    def test_adapter_close_orders_rf_power_then_resources_and_retries_only_failed_close(self):
        events = []
        resources = [
            _Resource(name="signal", events=events, fail_close=True),
            _Resource(name="spectrum", events=events),
            _Resource(name="power", events=events),
        ]
        drivers = [
            SignalGeneratorDriver(VisaScpiTransport(resources[0])),
            ScpiSpectrumAnalyzerDriver(VisaScpiTransport(resources[1])),
            ScpiPowerSupplyDriver(VisaScpiTransport(resources[2])),
        ]
        session = ManagedInstrumentSession(*drivers, power_channels=("CH1", "CH2"))
        adapter = PortMeasurementAdapter(session)
        session.validate()
        session.connect()
        session.prepare(frequency_hz=1e9, bandwidth_hz=1e6)
        session.set_rf_enabled(True)
        session.mark_powered(channels=("CH1", "CH2"))
        events.clear()

        errors = adapter.close_all(close_rf=True)

        self.assertEqual(len(errors), 1)
        self.assertEqual(session.state, InstrumentState.STOPPING)
        self.assertEqual(events[0], ("signal", "write", "OUTP:STAT OFF"))
        power_off = [
            index for index, event in enumerate(events)
            if event == ("power", "write", ":OUTPut CH2,OFF")
            or event == ("power", "write", ":OUTPut CH1,OFF")
        ]
        resource_close = [
            index for index, event in enumerate(events) if event[1] == "close"
        ]
        self.assertEqual(len(power_off), 2)
        self.assertEqual(
            {events[index] for index in power_off},
            {("power", "write", ":OUTPut CH1,OFF"),
             ("power", "write", ":OUTPut CH2,OFF")},
        )
        self.assertLess(events.index(("signal", "write", "OUTP:STAT OFF")), min(power_off))
        self.assertLess(max(power_off), min(resource_close))
        self.assertEqual(
            [events[index] for index in resource_close],
            [("spectrum", "close"), ("power", "close"), ("signal", "close")],
        )
        write_count = sum(event[1] == "write" for event in events)

        resources[0].fail_close = False
        self.assertEqual(adapter.close_all(close_rf=True), [])
        self.assertEqual(events[-1], ("signal", "close"))
        self.assertEqual(
            sum(event[1] == "write" for event in events),
            write_count,
            "重试不得重复 RF 或电源命令",
        )
        self.assertEqual(
            len(events), write_count + 6,
            "首次关断包含两条逐路回读，重试只补做失败的资源关闭",
        )
        self.assertIs(session.state, InstrumentState.CLEANED)
        self.assertEqual([resource.close_calls for resource in resources], [2, 1, 1])

    def test_adapter_close_recorder_failure_after_off_keeps_source_and_retries_idempotently(self):
        events = []
        resources = [
            _Resource(name="signal", events=events),
            _Resource(name="spectrum", events=events),
            _Resource(name="power", events=events),
        ]
        state = {"fail": True, "failures": 0}

        class _RecorderFailure(RuntimeError):
            pass

        def recorder(operation, command, *rest):
            if state["fail"] and operation == "write" and command == "OUTP:STAT OFF":
                state["failures"] += 1
                raise _RecorderFailure("recorder failed after OUTP:STAT OFF")

        drivers = [
            SignalGeneratorDriver(VisaScpiTransport(resources[0], recorder=recorder)),
            ScpiSpectrumAnalyzerDriver(VisaScpiTransport(resources[1])),
            ScpiPowerSupplyDriver(VisaScpiTransport(resources[2])),
        ]
        session = ManagedInstrumentSession(*drivers)
        adapter = PortMeasurementAdapter(session)
        session.validate()
        session.connect()
        session.prepare(frequency_hz=1e9, bandwidth_hz=1e6)
        session.set_rf_enabled(True)
        events.clear()

        errors = adapter.close_all(close_rf=True)

        off_writes = [
            event for event in events if event == ("signal", "write", "OUTP:STAT OFF")
        ]
        self.assertEqual(len(off_writes), 2)
        self.assertEqual(state["failures"], 2)
        self.assertEqual(len(errors), 2)
        self.assertIsInstance(errors[0], _RecorderFailure)
        self.assertIn("OUTP:STAT OFF", str(errors[0]))
        self.assertIn("cleanup failed", str(errors[1]))
        self.assertIs(session.state, InstrumentState.STOPPING)
        self.assertFalse(adapter._session_cleaned)
        self.assertTrue(drivers[0].connected)
        self.assertFalse(drivers[0].closed)
        self.assertTrue(drivers[0].rf_enabled)
        self.assertIn(drivers[0], session._attempted)
        self.assertIn(drivers[0], session._connected)
        self.assertEqual([r.close_calls for r in resources], [0, 1, 1])
        self.assertTrue(drivers[1].closed)
        self.assertTrue(drivers[2].closed)
        self.assertFalse(any(event[1] == "query" for event in events))

        state["fail"] = False
        events.clear()

        self.assertEqual(adapter.close_all(close_rf=True), [])

        self.assertEqual(
            [event for event in events if event == ("signal", "write", "OUTP:STAT OFF")],
            [("signal", "write", "OUTP:STAT OFF"), ("signal", "write", "OUTP:STAT OFF")],
        )
        self.assertEqual(
            [event for event in events if event[1] == "write" and event[0] != "signal"], []
        )
        self.assertEqual([event for event in events if event[1] == "close"], [("signal", "close")])
        self.assertFalse(any(event[1] == "query" for event in events))
        self.assertEqual([r.close_calls for r in resources], [1, 1, 1])
        self.assertIs(session.state, InstrumentState.CLEANED)
        self.assertTrue(adapter._session_cleaned)
        self.assertTrue(all(driver.closed for driver in drivers))
        self.assertEqual(session._attempted, [])
        self.assertEqual(session._connected, [])

        events.clear()
        self.assertEqual(adapter.close_all(close_rf=True), [])
        self.assertEqual(adapter.close_all(close_rf=True), [])
        self.assertEqual(events, [])
        self.assertEqual([r.close_calls for r in resources], [1, 1, 1])
        self.assertIs(session.state, InstrumentState.CLEANED)

    def test_unknown_rf_state_with_disconnected_source_is_not_released(self):
        class UnknownSource:
            connected = False
            closed = False
            transport = None

            def connect(self, *, timeout_s):
                pass

            def close(self, *, timeout_s):
                raise AssertionError("RF 未确认时不得释放")

        class PassiveDevice:
            connected = False
            closed = False

            def connect(self, *, timeout_s):
                pass

            def close(self, *, timeout_s):
                self.closed = True

        source = UnknownSource()
        session = ManagedInstrumentSession(source, PassiveDevice(), PassiveDevice())
        session.validate()
        session.connect()
        with self.assertRaisesRegex(RuntimeError, "cleanup failed"):
            session.close()
        self.assertIn(source, session._attempted)
        self.assertEqual(session.state, InstrumentState.STOPPING)


if __name__ == "__main__":
    unittest.main()
