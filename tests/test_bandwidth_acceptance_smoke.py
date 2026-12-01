"""Offline coverage for the gated spectrum-analyzer bandwidth acceptance."""

import tempfile
import unittest
from pathlib import Path

from hardware.bandwidth_acceptance_smoke import execute_and_write_bandwidth_report
from hardware.read_only_smoke import SmokeExecutionError


class _SpectrumAnalyzerResource:
    def __init__(self, *, identity="Ceyear Technologies,4082F,QZNI000866,1.12.04",
                 clamp_rbw=False, fail_restore=False, fail_bandwidth_read=False):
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
        self.fail_bandwidth_read = fail_bandwidth_read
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
            self.rbw_hz = 2e6 if self.clamp_rbw and value == 1e6 else value
        elif head == "BAND:VID":
            self.vbw_hz = float(argument)
        elif head == "FREQ:CENT":
            value = float(argument)
            if self.fail_restore and value == 1.9e9:
                raise RuntimeError("simulated center-frequency restore failure")
            self.center_hz = value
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
            "FREQ:CENT?": str(self.center_hz),
            "FREQ:SPAN?": str(self.span_hz),
            "BAND:RES?": str(self.rbw_hz),
            "BAND:VID?": str(self.vbw_hz),
            "BAND:RES:AUTO?": "1" if self.rbw_auto else "0",
            "BAND:VID:AUTO?": "1" if self.vbw_auto else "0",
        }
        if self.fail_bandwidth_read and command == "BAND:VID?":
            raise RuntimeError("simulated bandwidth readback failure")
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
            config_path=config_path,
            hardware_root=hardware_root,
            resource_manager_factory=lambda: manager,
        )
        return report, manager, hardware_root / "result.local.json"

    def test_auto_and_manual_start_both_end_in_fixed_manual_state_and_restore_geometry(self):
        resource = _SpectrumAnalyzerResource()
        report, manager, report_path = self._run(resource)

        self.assertEqual(report["devices"]["spectrum_analyzer"]["identity"], resource.identity)
        self.assertTrue(report["resources_closed"])
        self.assertTrue(resource.closed)
        self.assertTrue(manager.closed)
        self.assertTrue(report_path.is_file())
        result = report["devices"]["spectrum_analyzer"]
        self.assertEqual(result["auto_start"]["before"]["rbw_auto"], True)
        self.assertEqual(result["auto_start"]["before"]["vbw_auto"], True)
        self.assertEqual(result["manual_start"]["before"]["rbw_hz"], 300e3)
        self.assertEqual(result["manual_start"]["before"]["vbw_hz"], 100e3)
        for state in (result["auto_start"]["after"], result["manual_start"]["after"], result["final_bandwidth"]):
            self.assertFalse(state["rbw_auto"])
            self.assertFalse(state["vbw_auto"])
            self.assertEqual(state["rbw_hz"], 1e6)
            self.assertEqual(state["vbw_hz"], 300e3)
        self.assertEqual(result["restored_geometry"], result["original_geometry"])
        self.assertEqual(
            [item[1] for item in resource.operations if item[0] == "write" and item[1].startswith("BAND:")].count(
                "BAND:RES 1e+06"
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

    def test_bandwidth_read_error_fails_acceptance(self):
        resource = _SpectrumAnalyzerResource(fail_bandwidth_read=True)
        with self.assertRaises(SmokeExecutionError) as raised:
            self._run(resource)

        self.assertIn("BAND:VID?", str(raised.exception))
        self.assertIn("ScpiTransportError", raised.exception.report["error"])
        self.assertIn("BAND:VID?", raised.exception.report["error"])
        self.assertTrue(resource.closed)

    def test_geometry_restore_error_fails_even_if_bandwidth_is_valid(self):
        resource = _SpectrumAnalyzerResource(fail_restore=True)
        with self.assertRaises(SmokeExecutionError) as raised:
            self._run(resource)

        self.assertIn("restore failed", str(raised.exception).lower())
        self.assertTrue(raised.exception.report["devices"]["spectrum_analyzer"]["restore_errors"])

    def test_unsupported_identity_fails_before_any_write(self):
        resource = _SpectrumAnalyzerResource(identity="Other Vendor,4082F,123,1.0")
        with self.assertRaises(SmokeExecutionError) as raised:
            self._run(resource)

        self.assertIn("Ceyear 4082F", str(raised.exception))
        self.assertFalse(any(operation == "write" for operation, _ in resource.operations))
        self.assertTrue(resource.closed)


if __name__ == "__main__":
    unittest.main()
