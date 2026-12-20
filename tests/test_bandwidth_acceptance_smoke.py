"""Offline coverage for the gated spectrum-analyzer bandwidth acceptance."""

import tempfile
import unittest
from pathlib import Path

from pyvisa import constants, errors

from hardware.bandwidth_acceptance_smoke import execute_and_write_bandwidth_report
from hardware.read_only_smoke import SmokeExecutionError
from instrument.transport import ScpiTransportError


class _SpectrumAnalyzerResource:
    def __init__(self, *, identity="Ceyear Technologies,4082F,QZNI000866,1.12.04",
                 clamp_rbw=False, fail_restore=False, fail_restore_read=False,
                 bandwidth_read_error=None, fail_fixed_apply=False):
        self.timeout = None
        self.identity = identity
        self.center_hz = 1.9e9
        self.span_hz = 5e6
        self.rbw_hz = 250e3
        self.vbw_hz = 150e3
        self.rbw_auto = False
        self.vbw_auto = False
        self.clamp_rbw = clamp_rbw
        self.fail_restore = fail_restore
        self.fail_restore_read = fail_restore_read
        self.bandwidth_read_error = bandwidth_read_error
        self.fail_fixed_apply_on = (
            1 if fail_fixed_apply is True else int(fail_fixed_apply) if fail_fixed_apply else None
        )
        self.fixed_apply_attempts = 0
        self.restore_attempted = False
        self.operations = []
        self.closed = False

    def write(self, command):
        self.operations.append(("write", command))
        head, *args = command.split()
        argument = args[0] if args else ""
        if head == "BAND:RES:AUTO":
            self.rbw_auto = argument == "ON"
        elif head == "BAND:VID:AUTO":
            self.vbw_auto = argument == "ON"
        elif head == "BAND:RES":
            value = float(argument)
            if value == 10e3:
                self.fixed_apply_attempts += 1
            if value == 10e3 and self.fixed_apply_attempts == self.fail_fixed_apply_on:
                raise RuntimeError("simulated fixed-bandwidth write failure")
            self.rbw_hz = 2e6 if self.clamp_rbw and value == 10e3 else value
        elif head == "BAND:VID":
            self.vbw_hz = float(argument)
        elif head == "FREQ:CENT":
            value = float(argument)
            if self.fail_restore and value == 1.9e9:
                raise RuntimeError("simulated center-frequency restore failure")
            self.center_hz = value
            self.restore_attempted = value == 1.9e9
        elif head == "FREQ:SPAN":
            self.span_hz = float(argument)
        else:
            raise AssertionError(f"Unexpected SCPI write: {command}")

    def query(self, command):
        self.operations.append(("query", command))
        responses = {
            "*IDN?": self.identity,
            "SYST:ERR?": '+0,"No Error"',
            "*OPC?": "1",
            "FREQ:CENT?": str(2.0e9 if self.fail_restore_read and self.restore_attempted else self.center_hz),
            "FREQ:SPAN?": str(self.span_hz),
            "BAND:RES?": str(self.rbw_hz),
            "BAND:VID?": str(self.vbw_hz),
            "BAND:RES:AUTO?": "1" if self.rbw_auto else "0",
            "BAND:VID:AUTO?": "1" if self.vbw_auto else "0",
        }
        if self.bandwidth_read_error is not None and command == "BAND:VID?":
            raise self.bandwidth_read_error
        if command not in responses:
            raise AssertionError(f"Unexpected SCPI query: {command}")
        return responses[command]

    def close(self):
        self.closed = True


class _ResourceManager:
    def __init__(self, resource):
        self.resource = resource
        self.opened_addresses = []
        self.closed = False

    def open_resource(self, address, *, open_timeout):
        self.opened_addresses.append((address, open_timeout))
        return self.resource

    def close(self):
        self.closed = True


class BandwidthAcceptanceSmokeTests(unittest.TestCase):
    def _run(self, resource):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        hardware_root = Path(temporary.name) / "hardware"
        hardware_root.mkdir()
        config_path = hardware_root / "smoke_config.local.json"
        config_path.write_text("{}", encoding="utf-8")
        manager = _ResourceManager(resource)
        report = execute_and_write_bandwidth_report(
            {
                "environment": "hardware_smoke",
                "smoke_mode": "bandwidth_acceptance",
                "max_action_count": 0,
                "result_path": "result.local.json",
                "devices": {"spectrum_analyzer": {"address": "sim::analyzer", "timeout_ms": 4000}},
            },
            manager,
            config_path=config_path,
            hardware_root=hardware_root,
        )
        return report, manager, hardware_root / "result.local.json"

    def test_auto_and_manual_start_both_end_in_fixed_manual_state_and_restore_geometry(self):
        resource = _SpectrumAnalyzerResource()
        report, manager, report_path = self._run(resource)

        self.assertEqual(report["devices"]["spectrum_analyzer"]["identity"], resource.identity)
        self.assertTrue(report["resources_closed"])
        self.assertTrue(resource.closed)
        self.assertTrue(manager.closed)
        self.assertEqual(manager.opened_addresses, [("sim::analyzer", 4000)])
        self.assertTrue(report_path.is_file())
        idn_index = next(index for index, item in enumerate(resource.operations) if item == ("query", "*IDN?"))
        first_bandwidth_index = next(
            index for index, (operation, command) in enumerate(resource.operations)
            if operation == "write" and command.startswith("BAND:")
        )
        self.assertLess(idn_index, first_bandwidth_index)
        result = report["devices"]["spectrum_analyzer"]
        self.assertEqual(result["auto_start"]["before"]["rbw_auto"], True)
        self.assertEqual(result["auto_start"]["before"]["vbw_auto"], True)
        self.assertEqual(result["manual_start"]["before"]["rbw_hz"], 300e3)
        self.assertEqual(result["manual_start"]["before"]["vbw_hz"], 100e3)
        for state in (result["auto_start"]["after"], result["manual_start"]["after"], result["final_bandwidth"]):
            self.assertFalse(state["rbw_auto"])
            self.assertFalse(state["vbw_auto"])
            self.assertEqual(state["rbw_hz"], 10e3)
            self.assertEqual(state["vbw_hz"], 3e3)
        self.assertEqual(result["restored_geometry"], result["original_geometry"])
        self.assertEqual(
            [item[1] for item in resource.operations if item[0] == "write" and item[1].startswith("BAND:")].count(
                "BAND:RES 10000"
            ),
            2,
        )

    def test_bandwidth_mismatch_fails_and_still_restores_geometry(self):
        resource = _SpectrumAnalyzerResource(clamp_rbw=True)
        with self.assertRaises(SmokeExecutionError) as raised:
            self._run(resource)

        self.assertIn("BAND:RES?", str(raised.exception))
        result = raised.exception.report["devices"]["spectrum_analyzer"]
        self.assertEqual(result["restored_geometry"], result["original_geometry"])
        self.assertTrue(resource.closed)

    def test_explicit_visa_bandwidth_read_error_fails_acceptance(self):
        visa_error = errors.VisaIOError(constants.StatusCode.error_io)
        resource = _SpectrumAnalyzerResource(bandwidth_read_error=visa_error)
        with self.assertRaises(SmokeExecutionError) as raised:
            self._run(resource)

        self.assertIn("BAND:VID?", str(raised.exception))
        self.assertIn("ScpiTransportError", raised.exception.report["error"])
        self.assertIn("BAND:VID?", raised.exception.report["error"])
        self.assertIsInstance(raised.exception.__cause__, ScpiTransportError)
        self.assertIs(raised.exception.__cause__.original_error, visa_error)
        self.assertTrue(resource.closed)

    def test_unknown_bandwidth_read_error_keeps_original_type(self):
        failure = RuntimeError("simulated bandwidth readback failure timeout")
        resource = _SpectrumAnalyzerResource(bandwidth_read_error=failure)
        with self.assertRaises(SmokeExecutionError) as raised:
            self._run(resource)

        self.assertIn("RuntimeError: simulated bandwidth readback failure", raised.exception.report["error"])
        self.assertNotIn("ScpiTransportError", raised.exception.report["error"])
        self.assertNotIn("ScpiTransportTimeoutError", raised.exception.report["error"])
        self.assertIs(raised.exception.__cause__, failure)
        self.assertTrue(resource.closed)

    def test_geometry_restore_error_fails_even_if_bandwidth_is_valid(self):
        resource = _SpectrumAnalyzerResource(fail_restore=True)
        with self.assertRaises(SmokeExecutionError) as raised:
            self._run(resource)

        self.assertIn("restore failed", str(raised.exception).lower())
        self.assertTrue(raised.exception.report["devices"]["spectrum_analyzer"]["restore_errors"])

    def test_geometry_restore_readback_mismatch_fails(self):
        resource = _SpectrumAnalyzerResource(fail_restore_read=True)
        with self.assertRaises(SmokeExecutionError) as raised:
            self._run(resource)

        self.assertIn("Restore verification", raised.exception.report["error"])
        self.assertTrue(resource.closed)

    def test_failure_during_auto_start_restores_original_bandwidth_and_auto_state(self):
        resource = _SpectrumAnalyzerResource(fail_fixed_apply=True)
        with self.assertRaises(SmokeExecutionError) as raised:
            self._run(resource)

        result = raised.exception.report["devices"]["spectrum_analyzer"]
        self.assertEqual(result["original_bandwidth"]["rbw_hz"], 250e3)
        self.assertEqual(result["original_bandwidth"]["vbw_hz"], 150e3)
        self.assertFalse(result.get("bandwidth_restore_errors"))
        self.assertEqual(resource.rbw_hz, 250e3)
        self.assertEqual(resource.vbw_hz, 150e3)
        self.assertFalse(resource.rbw_auto)
        self.assertFalse(resource.vbw_auto)

    def test_failure_during_manual_probe_restores_original_bandwidth(self):
        resource = _SpectrumAnalyzerResource(fail_fixed_apply=2)
        # AUTO 起始状态的 helper 成功，第二次（手动起始状态）helper 失败。
        with self.assertRaises(SmokeExecutionError):
            self._run(resource)

        self.assertEqual(resource.rbw_hz, 250e3)
        self.assertEqual(resource.vbw_hz, 150e3)
        self.assertFalse(resource.rbw_auto)
        self.assertFalse(resource.vbw_auto)

    def test_bandwidth_state_restore_failure_is_reported(self):
        resource = _SpectrumAnalyzerResource(fail_fixed_apply=True)
        original_write = resource.write

        def write(command):
            if command == "BAND:RES 250000":
                raise RuntimeError("simulated original RBW restore failure")
            return original_write(command)

        resource.write = write
        with self.assertRaises(SmokeExecutionError) as raised:
            self._run(resource)
        self.assertTrue(raised.exception.report["devices"]["spectrum_analyzer"]["bandwidth_restore_errors"])

    def test_unsupported_identity_fails_before_any_write(self):
        resource = _SpectrumAnalyzerResource(identity="Other Vendor,4082F,123,1.0")
        with self.assertRaises(SmokeExecutionError) as raised:
            self._run(resource)

        self.assertIn("Ceyear 4082F", str(raised.exception))
        self.assertFalse(any(operation == "write" for operation, _ in resource.operations))
        self.assertTrue(resource.closed)


if __name__ == "__main__":
    unittest.main()
