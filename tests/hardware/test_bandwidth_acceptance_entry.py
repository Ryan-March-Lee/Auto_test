import unittest
from pathlib import Path

import pyvisa

from hardware.bandwidth_acceptance_smoke import MODE, execute_and_write_bandwidth_report
from hardware.smoke_gate import load_gated_smoke_config


class HardwareBandwidthAcceptanceTests(unittest.TestCase):
    def test_fixed_bandwidth_from_auto_and_manual(self):
        config_path, config = load_gated_smoke_config()
        if config.get("smoke_mode") != MODE:
            self.skipTest("configured smoke mode is not bandwidth_acceptance")
        report = execute_and_write_bandwidth_report(
            config,
            config_path=config_path,
            hardware_root=Path(__file__).resolve().parents[2] / "hardware",
            resource_manager_factory=pyvisa.ResourceManager,
        )
        self.assertTrue(report["resources_closed"])


if __name__ == "__main__":
    unittest.main()
