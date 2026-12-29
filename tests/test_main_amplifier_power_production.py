"""Production-assembly offline evidence for main-amplifier power sequencing."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from application.errors import PowerCommunicationError
from application.measurements.amplifier_service import AmplifierMeasurementService
from application.ports.cancellation import CancellationToken
from application.ports.measurement_instrument import MainAmplifierPowerHandoff
from application.resume.safety_gate import ResumeSafetyGate
from instrument.measurement_factory import create_measurement_port
from instrument.power_control import PowerControlError
from tests.support.spectrum_bandwidth import BandwidthState, SPECTRUM_IDENTITY
from tests.contract_doubles import amplifier_inputs
from tests.fakes import safety_cleanup_for


DUT = ("S1/CH1", "S2/CH2", "S3/CH1")
DRIVER = ("S3/CH2", "S2/CH1")
SCOPE = DUT + DRIVER
ADDRESSES = {"S1": "PS1", "S2": "PS2", "S3": "PS3"}
FULL_CODES = {"S1": "TEST000000000", "S2": "TEST000000001", "S3": "TEST000000002"}


def _route(tokens, delay=0.0):
    return {
        "power_sequence": [
            {"supply_id": token.split("/", 1)[0], "channel": token.split("/", 1)[1]}
            for token in tokens
        ],
        "inter_channel_delay_s": delay,
    }


def _config(*, dut=DUT, driver=DRIVER, drain="S1/CH1"):
    supplies = {}
    for index, supply_id in enumerate(ADDRESSES):
        channels = {}
        for channel in ("CH1", "CH2"):
            channels[channel] = {
                "voltage": {"value": 10.0, "protection": 12.0, "protection_enabled": True},
                "current": {"value": 1.0, "protection": 1.5, "protection_enabled": True},
            }
        supplies[supply_id] = {
            "enabled": True,
            "model": "DP832A",
            "full_code": FULL_CODES[supply_id],
            "label": supply_id,
            "address": ADDRESSES[supply_id],
            "channels": channels,
        }
    return {
        "instruments": {
            "signal_generator": {
                "enabled": True, "model": "SMW200A", "label": "SG",
                "full_code": "SG-TEST", "address": "SG",
                "min_frequency_hz": 1e6, "max_frequency_hz": 20e9,
                "min_power_dbm": -120.0, "max_power_dbm": 20.0,
            },
            "spectrum_analyzer": {
                "enabled": True, "model": "4082F", "address": "SA",
            },
            "power_supplies": supplies,
        },
        "power_supply_assignment": {
            "dut_amplifier": {"power_plan": _route(dut, 0.25)},
            "driver_amplifier": {"power_plan": _route(driver, 0.4)},
        },
        "dut_config": {"drain_channel": {
            "supply_id": drain.split("/", 1)[0], "channel": drain.split("/", 1)[1],
        }},
    }


class _VisaDevice:
    """SCPI boundary with independent output, protection and measurement readbacks."""

    def __init__(self, address, events, *, identity=None):
        self.address = address
        self.events = events
        self.identity = identity
        self.closed = False
        self.timeout = 5_000
        self.outputs = {"CH1": False, "CH2": False, "CH3": False}
        self.setpoints = {}
        self.protections = {}
        self.alarms = {}
        self.read_overrides = {}
        self.fail_on = set()
        self.drop_on = set()
        self.fail_off = set()
        self.voltage_delta = {}
        self.fail_read_once = set()
        self.rf = False
        self.bandwidth = BandwidthState()
        self.continuous = True

    def write(self, command):
        self.events.append(("write", self.address, command))
        self.bandwidth.write(command)
        if self.address == "SG" and command.startswith("OUTP:STAT "):
            self.rf = command.endswith("ON")
            self.events.append(("rf_command", "ON" if self.rf else "OFF"))
            return
        if self.address == "SA" and command.startswith("INIT:CONT "):
            self.continuous = command.endswith("ON")
            return
        if self.address not in ADDRESSES.values():
            return
        if command.startswith(":OUTPut "):
            value = command.split(None, 1)[1]
            channel, enabled = value.split(",")
            supply_id = next(name for name, address in ADDRESSES.items() if address == self.address)
            token = f"{supply_id}/{channel}"
            if enabled == "ON" and token in self.fail_on:
                raise OSError(f"injected ON failure {token}")
            if enabled == "OFF" and token in self.fail_off:
                raise ConnectionError(f"injected OFF failure {token}")
            self.outputs[channel] = enabled == "ON"
            self.events.append(("output_command", token, enabled))
            if enabled == "ON" and token in self.drop_on:
                raise OSError(f"injected lost ON acknowledgement {token}")
            return
        header, _, raw_value = command.partition(" ")
        if header.startswith(":SOURce"):
            self.setpoints[header] = raw_value
            if ":PROTection" in header:
                self.protections[header] = raw_value

    def query(self, command):
        self.events.append(("query", self.address, command))
        if command in self.fail_read_once:
            self.fail_read_once.remove(command)
            raise ConnectionError(f"injected query disconnect {command}")
        bandwidth = self.bandwidth.query(command)
        if bandwidth is not None:
            self.events.append(("readback", self.address, command, bandwidth))
            return str(bandwidth)
        if command in self.read_overrides:
            result = self.read_overrides[command]
            result = result() if callable(result) else result
            self.events.append(("readback", self.address, command, result))
            return str(result)
        if command == "*IDN?":
            result = self.identity or "RIGOL TECHNOLOGIES,DP832A,TEST,1.0"
        elif self.address == "SG" and command == "OUTP:STAT?":
            result = "1" if self.rf else "0"
        elif command == "CALC:MARK1:TRAC?":
            result = "1"
        elif command == "CALC:MARK1:X?":
            result = "1.0E9"
        elif command == "CALC:MARK1:Y?":
            result = "-20.0"
        elif command == "INIT:CONT?":
            result = "1" if self.continuous else "0"
        elif command == "TRAC1:TYPE?":
            result = "WRIT"
        elif command == "TRAC1:UPD?":
            result = "1"
        elif command == "SWE:POIN?":
            result = "1001"
        elif command == "SYST:ERR?":
            result = '+0,"No Error"'
        elif command == "*OPC?":
            result = "1"
        elif command.startswith("OUTP? "):
            result = "1" if self.outputs[command.split()[1]] else "0"
        elif command.startswith(":OUTP:") and ":QUES?" in command:
            result = self.alarms.get(command, "NO")
        elif command.startswith(":OUTP:OVP? ") or command.startswith(":OUTP:OCP? "):
            kind = "OVP" if command.startswith(":OUTP:OVP?") else "OCP"
            channel = command.split()[1]
            quantity = "VOLTage" if kind == "OVP" else "CURRent"
            result = self.protections.get(
                f":SOURce{channel[-1]}:{quantity}:PROTection:STATe", "ON"
            )
        elif command.startswith(":OUTP:OVP:VAL? ") or command.startswith(":OUTP:OCP:VAL? "):
            kind, channel = command.split()[0].split(":")[2], command.split()[1]
            quantity = "VOLTage" if kind == "OVP" else "CURRent"
            result = self.protections.get(f":SOURce{channel[-1]}:{quantity}:PROTection", "12.0" if kind == "OVP" else "1.5")
        elif command.startswith(":SOURce"):
            result = self.setpoints.get(command, "10.0" if ":VOLTage?" in command else "1.0")
        elif command.startswith(":MEASure:VOLTage? "):
            channel = command.split()[-1]
            result = 10.0 + self.voltage_delta.get(channel, 0.0) if self.outputs[channel] else 0.0
        elif command.startswith(":MEASure:CURRent? "):
            result = "0.2"
        else:
            result = "0"
        self.events.append(("readback", self.address, command, result))
        return str(result)

    def close(self):
        self.closed = True


class _Manager:
    def __init__(self, events):
        self.events = events
        self.resources = {}
        self.closed = False

    def open_resource(self, address, **kwargs):
        self.events.append(("open", address))
        identity = SPECTRUM_IDENTITY if address == "SA" else None
        if address == "SG":
            identity = "Rohde&Schwarz,SMW200A,SG-TEST,1.0"
        for supply_id, supply_address in ADDRESSES.items():
            if address == supply_address:
                identity = f"RIGOL TECHNOLOGIES,DP832A,{FULL_CODES[supply_id]},1.0"
        resource = _VisaDevice(address, self.events, identity=identity)
        previous = self.resources.get(address)
        if previous is not None:
            resource.outputs = dict(previous.outputs)
            resource.setpoints = dict(previous.setpoints)
            resource.protections = dict(previous.protections)
            resource.alarms = dict(previous.alarms)
            resource.voltage_delta = dict(previous.voltage_delta)
        self.resources[address] = resource
        return resource

    def close(self):
        self.closed = True


def _build(*, config=None):
    events = []
    manager = _Manager(events)
    with patch("instrument.measurement_factory._open_resource_manager", return_value=manager):
        port = create_measurement_port(
            config or _config(), mode="hardware", recovery_scanner_factory=lambda: None,
        )
    port.sleep_fn = lambda seconds: events.append(("wait", seconds))
    manager.port = port
    return port, manager, events


def _snapshot(manager):
    return {
        address: {
            "outputs": dict(resource.outputs),
            "closed": resource.closed,
            "setpoints": dict(resource.setpoints),
        }
        for address, resource in manager.resources.items()
    }


def _trace(name, before, manager, events, *, error=None, unresolved=()):
    print("AMP_POWER_EVIDENCE " + json.dumps({
        "scenario": name,
        "before": before,
        "after": _snapshot(manager),
        "power_state": manager.port.power_state_snapshot(),
        "events": events,
        "failure": None if error is None else f"{type(error).__name__}: {error}",
        "unresolved": list(unresolved),
    }, ensure_ascii=False, default=str))


class ProductionAssemblyPowerSequenceTests(unittest.TestCase):
    def _service(self, port, events, *, handoff=None, token=None):
        return AmplifierMeasurementService(
            amplifier_inputs(supplies=(("S1", "CH1"),), drain=("S1", "CH1")), port,
            {"cable_losses": {"1.0": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0}}},
            run_id="offline-amplifier", safety_cleanup=safety_cleanup_for(port),
            cancellation_token=token or CancellationToken(),
            sleep_fn=lambda seconds: events.append(("wait", seconds)),
            settle_delay_s=0.0, power_ready_handoff=handoff,
        )

    def _inject_during_stability_wait(self, port, events, fault, target):
        resource = port.session.power_supply.supplies[target.split("/")[0]].transport.resource
        channel = target.split("/")[1]
        if fault == "alarm":
            resource.alarms[f":OUTP:OVP:QUES? {channel}"] = "YES"
        elif fault == "threshold":
            resource.read_overrides[f":OUTP:OVP:VAL? {channel}"] = "14.0"
        elif fault == "missing":
            resource.read_overrides[f":MEASure:VOLTage? {channel}"] = "NAN"
        elif fault == "bias":
            resource.voltage_delta[channel] = -3.0
        elif fault == "ocp":
            resource.alarms[f":OUTP:OCP:QUES? {channel}"] = "YES"
        elif fault == "protection_off":
            resource.read_overrides[f":OUTP:OVP? {channel}"] = "OFF"
        events.append(("fault_injected", fault, target))

    def test_ordinary_service_path_runs_scan_and_cleans_up(self):
        port, manager, events = _build()
        before = _snapshot(manager)
        result = self._service(port, events).run()
        self.assertTrue(result["complete"])
        on = [event[1] for event in events if event[0] == "output_command" and event[2] == "ON"]
        self.assertEqual(on, list(SCOPE))
        self.assertEqual([event[1] for event in events if event[0] == "wait"], [0.25, 0.25, 0.4, 2.0, 0.0])
        self.assertGreaterEqual(sum(event[0] == "rf_command" and event[1] == "ON" for event in events), 1)
        self.assertLess(min(i for i, e in enumerate(events) if e[0] == "readback" and e[2].startswith(":MEASure:CURRent?")), next(i for i, e in enumerate(events) if e[0] == "rf_command" and e[1] == "ON"))
        _trace("ordinary_service", before, manager, events)

    def test_production_routing_same_and_cross_supply_channel_numbers(self):
        port, manager, events = _build()
        port.power_on_main_amplifier()
        port.verify_main_amplifier_power()
        self.assertEqual(port.main_amplifier_power_plan(), SCOPE)
        self.assertEqual(
            [(event[1], event[2]) for event in events if event[0] == "output_command" and event[2] == "ON"],
            [("S1/CH1", "ON"), ("S2/CH2", "ON"), ("S3/CH1", "ON"), ("S3/CH2", "ON"), ("S2/CH1", "ON")],
        )
        _trace("three_supply_ch1_ch2", {}, manager, events)

    def test_group_on_failure_and_lost_acknowledgement_at_each_position(self):
        for group, tokens in (("dut", DUT), ("driver", DRIVER)):
            for index, token in enumerate(tokens):
                for kind in ("failure", "lost_ack"):
                    with self.subTest(group=group, token=token, kind=kind):
                        port, manager, events = _build()
                        resource = manager.resources[ADDRESSES[token.split("/")[0]]]
                        (resource.fail_on if kind == "failure" else resource.drop_on).add(token)
                        before = _snapshot(manager)
                        error = None
                        try:
                            port.power_on_main_amplifier()
                        except Exception as caught:
                            error = caught
                        self.assertIsNotNone(error)
                        self.assertFalse(any(e[0] == "rf_command" and e[1] == "ON" for e in events))
                        off = [event[1] for event in events if event[0] == "output_command" and event[2] == "OFF"]
                        attempted = [event[1] for event in events if event[0] == "output_command" and event[2] == "ON"]
                        final_on = {
                            f"{supply_id}/{channel}"
                            for supply_id, address in ADDRESSES.items()
                            for channel, enabled in manager.resources[address].outputs.items()
                            if enabled
                        }
                        self.assertTrue(final_on.issubset(set(port.session.possible_power_channels)))
                        self.assertTrue(set(off).issubset(set(SCOPE)))
                        if group == "dut":
                            self.assertFalse(any(
                                event[0] == "output_command" and event[1] in DRIVER and event[2] == "ON"
                                for event in events
                            ))
                        _trace(f"{group}_{index}_{kind}", before, manager, events, error=error, unresolved=port.session.possible_power_channels)

    def test_cancel_between_groups_and_during_final_stability_wait(self):
        for point in ("between_groups", "stability_wait"):
            port, manager, events = _build()
            before = _snapshot(manager)
            last_dut_on = {"seen": False}
            token = CancellationToken()
            service = self._service(port, events, token=token)
            def cancel_at_point():
                if point == "between_groups":
                    dut_on = [e[1] for e in events if e[0] == "output_command" and e[2] == "ON" and e[1] in DUT]
                    driver_on = [e[1] for e in events if e[0] == "output_command" and e[2] == "ON" and e[1] in DRIVER]
                    if len(dut_on) == len(DUT) and not driver_on and not last_dut_on["seen"]:
                        last_dut_on["seen"] = True
                        token.request_stop(reason="cancel after final DUT ON before Driver ON")
                token.raise_if_cancelled()
            service._check_cancelled = cancel_at_point
            if point == "stability_wait":
                def cancel_during_wait(seconds):
                    events.append(("wait", seconds))
                    token.request_stop(reason="cancel during final stability wait")
                service.sleep_fn = cancel_during_wait
            error = None
            try:
                service.run()
            except Exception as caught:
                error = caught
            self.assertIsNotNone(error)
            self.assertFalse(any(e[0] == "rf_command" and e[1] == "ON" for e in events))
            if point == "between_groups":
                self.assertTrue(last_dut_on["seen"])
                self.assertFalse(any(e[0] == "output_command" and e[2] == "ON" and e[1] in DRIVER for e in events))
            off = [event[1] for event in events if event[0] == "output_command" and event[2] == "OFF"]
            self.assertTrue(set(off).issubset({event[1] for event in events if event[0] == "output_command" and event[2] == "ON"}))
            _trace(point, before, manager, events, error=error, unresolved=port.session.possible_power_channels)

    def test_ready_handoff_then_emergency_never_reenables_rf(self):
        port, manager, events = _build()
        port.power_on_main_amplifier()
        port.verify_main_amplifier_power()
        gate_session = SimpleNamespace(
            instrument=port,
            cleanup=lambda **kwargs: kwargs["power_cleanup"](),
        )
        ResumeSafetyGate._safe_startup_cleanup(
            None, gate_session, "amplifier", driver_enabled=True,
        )
        handoff = MainAmplifierPowerHandoff(port, "run:amplifier", port.main_amplifier_power_plan())
        handoff.invalidate()
        service = self._service(port, events, handoff=handoff)
        service._stage_task_id = "run:amplifier"
        invalidation_index = len(events)
        with self.assertRaisesRegex(RuntimeError, "已失效"):
            service._start_main_amplifier_power()
        with self.assertRaisesRegex(RuntimeError, "已失效"):
            handoff.consume(session=port, stage_task_id="run:amplifier", channels=port.main_amplifier_power_plan())
        self.assertFalse(any(e[0] == "rf_command" and e[1] == "ON" for e in events))
        self.assertFalse(any(e[0] == "output_command" and e[2] == "ON" for e in events[invalidation_index:]))
        _trace("ready_then_emergency", {}, manager, events, unresolved=port.session.possible_power_channels)

    def test_unexecuted_group_with_outputs_on_is_rejected(self):
        port, manager, events = _build()
        # Explicit single-group flow does not constitute the frozen main-plan execution.
        port.setup_dut_power()
        port.power_on_sequence()
        for token in DRIVER:
            supply_id, channel = token.split("/")
            manager.resources[ADDRESSES[supply_id]].outputs[channel] = True
        before = _snapshot(manager)
        error = None
        try:
            port.verify_main_amplifier_power()
        except Exception as caught:
            error = caught
        self.assertIsNotNone(error)
        self.assertIn("缺少通道", str(error))
        _trace("unexecuted_driver_readback_on", before, manager, events, error=error, unresolved=port.session.possible_power_channels)

    def test_single_group_cleanup_does_not_touch_unattempted_driver(self):
        port, manager, events = _build()
        port.setup_dut_power()
        port.power_on_sequence()
        events.clear()
        port.power_off_sequence()
        off = [event[1] for event in events if event[0] == "output_command" and event[2] == "OFF"]
        self.assertEqual(set(off), set(DUT))
        self.assertEqual(off[0], DUT[0])
        self.assertFalse(any(token in DRIVER for token in off))
        _trace("single_group_cleanup_scope", {}, manager, events, unresolved=port.session.possible_power_channels)

    def test_stage_end_confirms_rf_off_before_any_output_off(self):
        port, manager, events = _build()
        port.power_on_main_amplifier()
        port.rf_output_on()
        events.clear()
        port.end_stage()
        first_off = next(index for index, event in enumerate(events) if event[0] == "output_command" and event[2] == "OFF")
        first_rf_off = next(index for index, event in enumerate(events) if event[0] == "rf_command" and event[1] == "OFF")
        self.assertLess(first_rf_off, first_off)
        _trace("end_stage_rf_first", {}, manager, events, unresolved=port.session.possible_power_channels)

    def test_rf_off_confirmation_and_last_channel_protection_prepare_fail_closed(self):
        for scenario in ("rf_off_readback", "last_channel_protection"):
            port, manager, events = _build()
            before = _snapshot(manager)
            if scenario == "rf_off_readback":
                manager.resources["SG"].fail_read_once.add("OUTP:STAT?")
            else:
                manager.resources[ADDRESSES["S2"]].read_overrides[":OUTP:OVP? CH1"] = "OFF"
            error = None
            try:
                self._service(port, events).run()
            except Exception as caught:
                error = caught
            self.assertIsNotNone(error)
            self.assertFalse(any(e[0] == "output_command" and e[2] == "ON" for e in events))
            self.assertFalse(any(e[0] == "rf_command" and e[1] == "ON" for e in events))
            self.assertFalse(any(e[0] == "output_command" and e[2] == "OFF" for e in events))
            _trace(scenario, before, manager, events, error=error,
                   unresolved=port.session.possible_power_channels)

    def test_protection_and_bias_faults_block_rf(self):
        for fault in ("alarm", "threshold", "missing", "bias", "ocp", "protection_off"):
            port, manager, events = _build()
            service = self._service(port, events)
            target = SCOPE[-1]
            service.sleep_fn = lambda seconds, selected=fault, route=target: (
                events.append(("wait", seconds)),
                self._inject_during_stability_wait(port, events, selected, route),
            )
            before = _snapshot(manager)
            error = None
            try:
                service.run()
            except Exception as caught:
                error = caught
            self.assertIsNotNone(error)
            self.assertFalse(any(e[0] == "rf_command" and e[1] == "ON" for e in events))
            off = [event[1] for event in events if event[0] == "output_command" and event[2] == "OFF"]
            self.assertEqual(set(off), set(SCOPE))
            _trace(f"protection_{fault}", before, manager, events, error=error,
                   unresolved=port.session.possible_power_channels)

    def test_drain_interlock_failure_keeps_bias_and_retry_confirms_shutdown(self):
        port, manager, events = _build()
        port.power_on_main_amplifier()
        drain = manager.resources[ADDRESSES["S1"]]
        drain.fail_off.add("S1/CH1")
        before = _snapshot(manager)
        error = None
        try:
            port.power_off_main_amplifier()
        except Exception as caught:
            error = caught
        self.assertIsInstance(error, PowerControlError)
        self.assertTrue(drain.outputs["CH1"])
        unresolved = port.session.possible_power_channels
        self.assertTrue(unresolved)
        _trace("drain_interlock_failure", before, manager, events, error=error, unresolved=unresolved)
        before_retry = _snapshot(manager)
        drain.fail_off.clear()
        events.append(("retry", "operator_retry"))
        port.power_off_main_amplifier()
        self.assertFalse(drain.outputs["CH1"])
        _trace("drain_retry", before_retry, manager, events, unresolved=port.session.possible_power_channels)

    def test_drain_voltage_above_safe_threshold_retains_bias(self):
        config = _config()
        config["other_parameters"] = {"drain_safe_voltage_v": 1.0}
        port, manager, events = _build(config=config)
        port.power_on_main_amplifier()
        drain = manager.resources[ADDRESSES["S1"]]
        drain.read_overrides[":MEASure:VOLTage? CH1"] = "2.0"
        before = _snapshot(manager)
        error = None
        try:
            port.power_off_main_amplifier()
        except Exception as caught:
            error = caught
        self.assertIsInstance(error, PowerControlError)
        self.assertTrue(drain.outputs["CH1"] is False)
        self.assertTrue(any(token.startswith("S1/") for token in port.session.possible_power_channels))
        _trace("drain_voltage_not_safe", before, manager, events, error=error,
               unresolved=port.session.possible_power_channels)

    def test_shutdown_hold_preserves_outputs_until_legal_retry_and_confirmed_close(self):
        port, manager, events = _build()
        port.power_on_main_amplifier()
        planned = port.main_amplifier_power_plan()
        port.hold_power_shutdown("injected unresolved drain state", supply_id="S1")
        before = _snapshot(manager)
        off_count_before = sum(
            event[0] == "output_command" and event[2] == "OFF" for event in events
        )

        errors = port.emergency_power_off_all()
        off_count_after_first = sum(
            event[0] == "output_command" and event[2] == "OFF" for event in events
        )
        first_state = port.power_state_snapshot()
        first_outputs = {
            token: manager.resources[ADDRESSES[token.split("/")[0]]].outputs[token.split("/")[1]]
            for token in planned
        }
        first_success = tuple(port._last_emergency_power_off_succeeded)
        repeated_errors = port.emergency_power_off_all()
        close_errors = port.close_all(close_rf=True)
        held_state = port.power_state_snapshot()
        held_outputs = {
            token: manager.resources[ADDRESSES[token.split("/")[0]]].outputs[token.split("/")[1]]
            for token in planned
        }
        held_resources = {
            supply_id: manager.resources[address].closed for supply_id, address in ADDRESSES.items()
        }
        held_signal_closed = manager.resources["SG"].closed
        off_count_while_held = sum(
            event[0] == "output_command" and event[2] == "OFF" for event in events
        )
        _trace(
            "shutdown_hold_blocked_repeated_emergency_and_close",
            before,
            manager,
            events,
            error=errors[0] if errors else None,
            unresolved=held_state["unresolved"],
        )

        self.assertEqual(len(errors), 1)
        self.assertIn("injected unresolved drain state", str(errors[0]))
        self.assertEqual(off_count_after_first, off_count_before)
        self.assertEqual(first_outputs, {token: True for token in planned})
        self.assertEqual(first_state["unresolved"], planned)
        self.assertEqual(first_state["successful_by_group"], {"dut": DUT, "driver": DRIVER})
        self.assertEqual(first_success, ())
        self.assertTrue(repeated_errors)
        self.assertTrue(close_errors)
        self.assertEqual(off_count_while_held, off_count_before)
        self.assertEqual(port._last_emergency_power_off_succeeded, [])
        self.assertEqual(held_outputs, {token: True for token in planned})
        self.assertEqual(held_state["unresolved"], planned)
        self.assertEqual(held_resources, {supply_id: False for supply_id in ADDRESSES})
        self.assertFalse(held_signal_closed)

        before_retry = _snapshot(manager)
        event_index = len(events)
        port.retry_held_power_shutdown()
        self.assertIsNone(port.session.power_shutdown_hold)
        self.assertEqual(port.close_all(close_rf=True), [])
        final_state = port.power_state_snapshot()
        final_outputs = {
            token: manager.resources[ADDRESSES[token.split("/")[0]]].outputs[token.split("/")[1]]
            for token in planned
        }
        final_events = events[event_index:]
        final_off = [
            event[1] for event in final_events
            if event[0] == "output_command" and event[2] == "OFF"
        ]
        final_readbacks = [
            (index, event[1], event[2].split()[1], event[3])
            for index, event in enumerate(final_events)
            if event[0] == "readback" and event[2].startswith("OUTP? ")
        ]
        self.assertEqual(final_outputs, {token: False for token in planned})
        self.assertEqual(final_off, ["S2/CH1", "S3/CH2", "S1/CH1", "S3/CH1", "S2/CH2"])
        self.assertEqual(
            {(address, channel) for _index, address, channel, _value in final_readbacks},
            {(ADDRESSES[token.split("/")[0]], token.split("/")[1]) for token in planned},
        )
        off_events = [
            (index, event[1]) for index, event in enumerate(final_events)
            if event[0] == "output_command" and event[2] == "OFF"
        ]
        for off_index, token in off_events:
            supply_id, channel = token.split("/")
            self.assertTrue(any(
                read_index > off_index and address == ADDRESSES[supply_id]
                and read_channel == channel and value == "0"
                for read_index, address, read_channel, value in final_readbacks
            ))
        self.assertEqual(final_state["unresolved"], ())
        self.assertEqual(final_state["successful_by_group"], {})
        self.assertTrue(all(manager.resources[address].closed for address in ADDRESSES.values()))
        _trace(
            "shutdown_hold_legal_retry_then_confirmed_close",
            before_retry,
            manager,
            events,
            unresolved=final_state["unresolved"],
        )

    def test_sampling_recovery_rechecks_the_complete_frozen_plan(self):
        for recovery_kind in ("power", "spectrum"):
            port, manager, events = _build()
            port.power_on_main_amplifier()
            off_supply = manager.resources[ADDRESSES["S2"]]
            off_supply.outputs["CH2"] = False
            before = _snapshot(manager)
            error = None
            try:
                if recovery_kind == "power":
                    port.recover_power_supply(
                        "S1", report=lambda *args: events.append(("recovery_report", *args)),
                        check_cancelled=lambda: None, verify_bias=True,
                    )
                else:
                    port.recover_spectrum_analyzer(check_cancelled=lambda: None)
                    port.verify_active_bias(check_cancelled=lambda: None)
            except Exception as caught:
                error = caught
            self.assertIsNotNone(error)
            self.assertFalse(any(e[0] == "rf_command" and e[1] == "ON" for e in events))
            self.assertIn("S2/CH2", str(error))
            _trace(f"sampling_{recovery_kind}_recovery_missing_group", before, manager, events, error=error, unresolved=port.session.possible_power_channels)

    def test_sampling_power_reconnect_rechecks_all_routes_before_resume(self):
        port, manager, events = _build()
        port.power_on_main_amplifier()
        before = _snapshot(manager)
        resource = manager.resources[ADDRESSES["S1"]]
        resource.fail_read_once.add(":MEASure:VOLTage? CH1")
        with self.assertRaises(PowerCommunicationError):
            port.power_supply.read_voltage_v("S1/CH1")
        port.recover_power_supply(
            "S1", report=lambda *args: events.append(("recovery_report", *args)),
            check_cancelled=lambda: None, verify_bias=True,
        )
        port.verify_active_bias(check_cancelled=lambda: None)
        self.assertEqual(len([e for e in events if e[0] == "open" and e[1] == "PS1"]), 2)
        _trace("sampling_power_reconnect_full_plan_pass", before, manager, events)

    def test_shutdown_reconnect_only_continues_shutdown(self):
        port, manager, events = _build()
        port.power_on_main_amplifier()
        before = _snapshot(manager)
        driver = manager.resources[ADDRESSES["S3"]]
        driver.fail_off.add("S3/CH2")
        with self.assertRaises(PowerCommunicationError):
            port.power_supply.set_output_enabled("S3/CH2", False)
        port.recover_power_supply(
            "S3", report=lambda *args: events.append(("recovery_report", *args)),
            check_cancelled=lambda: None, verify_bias=False,
        )
        manager.resources[ADDRESSES["S3"]].fail_off.clear()
        port.power_off_main_amplifier()
        self.assertFalse(any(e[0] == "rf_command" and e[1] == "ON" for e in events))
        self.assertTrue(all(not resource.outputs[channel] for resource in manager.resources.values() if resource.address in ADDRESSES.values() for channel in ("CH1", "CH2")))
        _trace("shutdown_reconnect_no_reenergize", before, manager, events, unresolved=port.session.possible_power_channels)


if __name__ == "__main__":
    unittest.main()
