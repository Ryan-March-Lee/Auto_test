"""扫描生命周期：共享发现会话的开始、结束、失败、取消、选择与关闭收尾。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from domain.instruments.models import InstrumentIdentity
from infrastructure.discovery.instrument_discovery import (
    SCAN_MODE_SIMULATED,
    InstrumentDiscoveryError,
    build_scanner,
)
from infrastructure.filesystem.paths import PathService
from infrastructure.persistence.instrument_registry import InstrumentRegistry
from presentation.qt.discovery_flow import DiscoveryPhase

from .support import DP832A_IDN, SMW_IDN, DiscoverySessionTestCase, registry


class DiscoverySessionLifecycleTests(DiscoverySessionTestCase):
    def test_scan_projects_one_ordered_row_per_device(self):
        panel = self.run_scan(self.make_panel())
        self.assertEqual(panel.card_count(), 4)
        self.assertEqual(panel.card_headings(), [
            "SMW200A（105462）", "DP832A（DP8B214901519）",
            "4082F（QZNI000866）", "未知设备 (N9020A)",
        ])
        self.assertEqual(panel.session.discovery_state()["hasResults"], True)

    def test_unknown_and_roleless_devices_are_visible_but_not_selectable(self):
        panel = self.run_scan(self.make_panel())
        unknown = panel.card_for("未知设备 (N9020A)")
        self.assertFalse(unknown.checkable)
        self.assertEqual(unknown.status, "未登记 · 不能应用")
        unknown.set_checked(True)
        self.assertFalse(unknown.is_checked())

    def test_selecting_a_card_delivers_role_and_identity(self):
        panel = self.run_scan(self.make_panel())
        panel.set_card_checked("SMW200A（105462）", True)
        assignments, problems = panel.selected_assignments()
        self.assertEqual(problems, [])
        self.assertEqual(assignments[0]["role"], "signal_generator")
        self.assertEqual(assignments[0]["full_code"], "105462")
        self.assertEqual(assignments[0]["address"], "TCPIP0::192.168.1.201::inst0::INSTR")
        self.assertTrue(assignments[0]["known"])
        panel.set_card_checked("SMW200A（105462）", False)
        self.assertFalse(panel.card_checked("SMW200A（105462）"))

    def test_duplicate_roles_are_reported(self):
        second = "Rohde&Schwarz,SMW200A,1412.0000K02/200001,5.20.043.47"
        def factory(_mode):
            devices = InstrumentRegistry()
            devices.upsert(InstrumentIdentity.from_idn(SMW_IDN), role="signal_generator")
            devices.upsert(InstrumentIdentity.from_idn(second), role="signal_generator")
            return build_scanner(registry=devices, mode=SCAN_MODE_SIMULATED,
                responses={("192.168.1.201", 5025): SMW_IDN, ("192.168.1.203", 5025): second}, timeout_s=0.02)
        panel = self.run_scan(self.make_panel(factory))
        for heading in panel.card_headings():
            panel.set_card_checked(heading, True)
        self.assertIn("重复选择", "；".join(panel.selected_assignments()[1]))

    def test_power_without_label_cannot_be_applied(self):
        panel = self.run_scan(self.make_panel())
        panel.set_card_checked("DP832A（DP8B214901519）", True)
        assignments, problems = panel.selected_assignments()
        self.assertEqual(assignments, [])
        self.assertIn("缩写设备码", "；".join(problems))

    def test_invalid_subnet_returns_to_idle_with_reason(self):
        panel = self.make_panel()
        panel.session.editSubnet("not-a-subnet")
        panel.request_scan()
        panel.worker.wait(5000)
        self.app.processEvents()
        self.finish_scan(panel)
        self.assertIs(panel.phase(), DiscoveryPhase.IDLE)
        self.assertIn("无法识别的扫描网段", panel.status_label.text())
        self.assertEqual(panel.card_count(), 0)

    def test_factory_failure_returns_to_idle_with_reason(self):
        def broken(_mode):
            raise InstrumentDiscoveryError("设备表损坏")
        panel = self.run_scan(self.make_panel(broken))
        self.assertIs(panel.phase(), DiscoveryPhase.IDLE)
        self.assertIn("无法开始扫描", panel.status_label.text())
        self.assertIn("设备表损坏", panel.status_label.text())

    def test_each_scan_starts_with_no_selection(self):
        panel = self.run_scan(self.make_panel())
        panel.set_card_checked("SMW200A（105462）", True)
        self.assertTrue(panel.card_checked("SMW200A（105462）"))
        self.run_scan(panel)
        self.assertEqual(panel.session.discovery_state()["selected"], False)

    def test_shutdown_during_scan_cancels_and_releases_worker(self):
        panel = self.make_panel()
        panel.request_scan()
        self.assertTrue(panel.shutdown())
        self.assertIsNone(panel.worker)
        self.assertFalse(panel.is_scanning())
        self.assertIs(panel.phase(), DiscoveryPhase.CLOSED)

class DiscoveryEnabledOfflineDefaultsTests(unittest.TestCase):
    """没有设备网络的开发机上，默认扫描器必须是模拟数据，绝不偷偷发真实连接。"""

    SUPPLY_IP = "192.168.1.140"

    def setUp(self):
        # 设备表是本机文件（``instruments.json`` 不入库）：这里显式给一份临时设备表
        # 与临时根，断言不依赖开发机上是否登记过仪器。
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.paths = PathService(self.root)
        self.registry = InstrumentRegistry(
            path=self.paths.instruments_file,
            document={
                "schema_version": 4,
                "instruments": [
                    {
                        "vendor": "Rohde&Schwarz",
                        "model": "SMW200A",
                        "full_code": "105462",
                        "role": "signal_generator",
                        "status": "online",
                        "current_ip": "192.168.1.201",
                        "options": [],
                        "known_ips": [
                            {
                                "ip": "192.168.1.201",
                                "idn_port": 5025,
                                "scpi_port": 5025,
                                "source": "scan",
                            }
                        ],
                    },
                    {
                        "vendor": "Ceyear Technologies",
                        "model": "4082F",
                        "full_code": "QZNI000866",
                        "role": "spectrum_analyzer",
                        "status": "online",
                        "current_ip": "192.168.1.202",
                        "options": [],
                        "known_ips": [
                            {
                                "ip": "192.168.1.202",
                                "idn_port": 5025,
                                "scpi_port": 5025,
                                "source": "scan",
                            }
                        ],
                    },
                    {
                        "vendor": "RIGOL TECHNOLOGIES",
                        "model": "DP832A",
                        "full_code": "DP8B214901519",
                        "role": "power_supply",
                        "status": "online",
                        "current_ip": self.SUPPLY_IP,
                        "options": [],
                        "known_ips": [
                            {
                                "ip": self.SUPPLY_IP,
                                "idn_port": 5555,
                                "scpi_port": 5555,
                                "source": "scan",
                            }
                        ],
                    },
                ],
            },
        )
        self.registry.save()
        network_probe = patch(
            "infrastructure.discovery.instrument_discovery.TcpIdnProbe.query_idn",
            side_effect=AssertionError("模拟模式不得打开真实连接"),
        )
        network_probe.start()
        self.addCleanup(network_probe.stop)

    def test_composition_factory_simulates_by_default_mode(self):
        from app.qt_composition import build_device_scanner_factory

        scanner = build_device_scanner_factory(self.paths)(SCAN_MODE_SIMULATED)
        result = scanner.scan("192.168.1.200/30")

        # /30 的两个可用地址都有演示响应：SMW200A 与 4082F。
        self.assertEqual(len(result.devices), 2)

    def test_default_factory_lists_every_registered_instrument_plus_one_unknown(self):
        """离线演示展示设备表里登记的全部仪器，并保留一台未登记设备。"""
        from app.qt_composition import build_device_scanner_factory

        registered = InstrumentRegistry.load(self.paths.instruments_file)
        scanner = build_device_scanner_factory(self.paths)(SCAN_MODE_SIMULATED)

        result = scanner.scan("192.168.1.0/24")

        self.assertEqual(
            {device.device_key for device in result.known},
            {instrument.device_key for instrument in registered.list()},
        )
        self.assertEqual(len(result.unknown), 1)
        self.assertEqual(result.unknown[0].identity.model, "N9020A")
        supply = next(device for device in result.known if device.identity.model == "DP832A")
        self.assertEqual(supply.ip, self.SUPPLY_IP)
