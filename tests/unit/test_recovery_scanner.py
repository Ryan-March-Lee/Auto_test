import unittest
from types import SimpleNamespace
from unittest.mock import patch

from domain.instruments.models import InstrumentIdentity
from infrastructure.discovery.recovery_scanner import RecoveryScannerAdapter, create_recovery_scanner
from instrument.recovery_scanning import RecoveryScanner


class RecoveryScannerAdapterTests(unittest.TestCase):
    def test_adapter_exposes_only_recovery_candidates_and_preserves_duplicates(self):
        first = InstrumentIdentity.from_idn("RIGOL TECHNOLOGIES,DP832A,DP8B214901519,00.01.16")
        second = InstrumentIdentity.from_idn("RIGOL TECHNOLOGIES,DP832A,DP8B214901519,00.01.16")
        discovered = [
            SimpleNamespace(ip="192.168.7.30", visa_address="TCPIP0::192.168.7.30::inst0::INSTR", identity=first),
            SimpleNamespace(ip="192.168.7.31", visa_address="TCPIP0::192.168.7.31::inst0::INSTR", identity=second),
            SimpleNamespace(ip="192.168.7.32", visa_address="TCPIP0::192.168.7.32::inst0::INSTR", identity=None),
        ]
        progress = []

        def scan(subnet, *, progress, resolve_duplicates):
            self.assertEqual(subnet, "192.168.7.0/24")
            self.assertFalse(resolve_duplicates)
            progress(0, 508)
            progress(508, 508)
            return SimpleNamespace(devices=discovered)

        with patch("infrastructure.discovery.recovery_scanner.InstrumentScanner") as factory:
            factory.return_value.scan.side_effect = scan
            result = create_recovery_scanner().scan(
                "192.168.7.0/24", progress=lambda done, total: progress.append((done, total))
            )

        factory.assert_called_once_with(timeout_s=0.25, max_workers=64)
        self.assertEqual(progress, [(0, 508), (508, 508)])
        self.assertEqual([device.ip for device in result.devices], [device.ip for device in discovered])
        self.assertEqual([device.identity for device in result.devices], [first, second, None])
        self.assertEqual(
            [device.visa_address for device in result.devices],
            [device.visa_address for device in discovered],
        )

    def test_factory_implements_recovery_scanner_contract(self):
        self.assertIsInstance(create_recovery_scanner(), RecoveryScanner)
        self.assertIsInstance(RecoveryScannerAdapter(), RecoveryScanner)


if __name__ == "__main__":
    unittest.main()
