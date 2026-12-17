"""设备发现集成测试的共享 fixture。

会话用例直接驱动共享 ``DiscoverySession``；宿主用例保留配置页、电源页与 QML 发现宿主的
真实协作。``_SessionPanelView`` 只把会话投影成旧测试使用的断言词汇，不创建 Widgets 面板。
"""

import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QCoreApplication, QEvent, QObject
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from application.device_binding import ApplyDeviceSelectionRequest
from domain.instruments.models import InstrumentIdentity
from infrastructure.discovery.instrument_discovery import (
    SCAN_MODE_NETWORK,
    SCAN_MODE_SIMULATED,
    build_scanner,
)
from infrastructure.discovery.simulated_network import demo_idn_responses
from infrastructure.persistence.instrument_registry import InstrumentRegistry
from presentation.qt.test_configuration_page import TestConfigurationPage
from presentation.qt.configuration_session import ConfigurationSession
from presentation.qt.discovery_host import DiscoveryHost
from presentation.qt.discovery_flow import DiscoveryPhase
from presentation.qt.power_configuration_host import PowerConfigurationHost
from presentation.qt.quick.discovery_session import DiscoverySession


SMW_IDN = "Rohde&Schwarz,SMW200A,1412.0000K02/105462,5.20.043.47"
DP832A_IDN = "RIGOL TECHNOLOGIES,DP832A,DP8B214901519,00.01.16"
DP832A_SECOND_IDN = "RIGOL TECHNOLOGIES,DP832A,DP8B174400885,00.01.16"
CEYEAR_IDN = "Ceyear Technologies,4082F,QZNI000866,1.12.04"

DEVICE_ROLES = {
    SMW_IDN: "signal_generator",
    DP832A_IDN: "power_supply",
    CEYEAR_IDN: "spectrum_analyzer",
}

MIGRATED_POWER_SUPPLIES = (
    {
        "vendor": "RIGOL TECHNOLOGIES", "model": "DP832A", "full_code": "DP8B214901519",
        "label": "DP8B1519", "role": "power_supply", "status": "online", "known_ips": [],
    },
    {
        "vendor": "RIGOL TECHNOLOGIES", "model": "DP832A", "full_code": "DP8B174400885",
        "label": "DP8B0885", "role": "power_supply", "status": "online", "known_ips": [],
    },
)


def registry(roles=None):
    registry = InstrumentRegistry()
    for idn in (SMW_IDN, DP832A_IDN, CEYEAR_IDN):
        registry.upsert(InstrumentIdentity.from_idn(idn), role=(roles or DEVICE_ROLES)[idn])
    return registry


def migrated_registry() -> InstrumentRegistry:
    return InstrumentRegistry(
        document={"schema_version": 4, "instruments": [dict(item) for item in MIGRATED_POWER_SUPPLIES]}
    )


def scanner_factory(mode):
    if mode == SCAN_MODE_NETWORK:
        raise AssertionError("测试不得发起真实网络扫描")
    return build_scanner(
        registry=registry(), mode=SCAN_MODE_SIMULATED,
        responses=demo_idn_responses(), timeout_s=0.02,
    )


def two_supply_factory(_mode):
    return build_scanner(
        registry=migrated_registry(), mode=SCAN_MODE_SIMULATED,
        responses={
            ("192.168.1.102", 5555): DP832A_IDN,
            ("192.168.1.108", 5555): DP832A_SECOND_IDN,
        },
        timeout_s=0.02,
    )


def six_device_factory(_mode):
    return build_scanner(
        registry=registry(), mode=SCAN_MODE_SIMULATED,
        responses={
            ("192.168.1.201", 5025): SMW_IDN,
            ("192.168.1.202", 5025): CEYEAR_IDN,
            ("192.168.1.102", 5555): DP832A_IDN,
            ("192.168.1.103", 5555): DP832A_SECOND_IDN,
            ("192.168.1.104", 5555): "RIGOL TECHNOLOGIES,DP832A,DP8B174700950,00.01.14",
            ("192.168.1.150", 5025): "Keysight Technologies,N9020A,MY51234567,A.18.21",
        },
        timeout_s=0.02,
    )


def apply_devices(page, assignments):
    return page.apply_device_selection(ApplyDeviceSelectionRequest.from_assignments(assignments))


def _flush_deferred_deletes() -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _destroy_widgets(*widgets) -> None:
    for widget in widgets:
        widget.close()
    for widget in widgets:
        widget.deleteLater()
    _flush_deferred_deletes()


class _SessionCardView:
    def __init__(self, owner, card):
        self.owner = owner
        self.key = card["key"]
        self.code_label = SimpleNamespace(text=card["code"])
        self.name_label = SimpleNamespace(text="·".join(filter(None, (card["model"], card["role"]))))
        self.address_label = SimpleNamespace(text=card["address"])
        self.checkable = card["selectable"]
        self.status = card["status"]
        self.detail = card["detail"]
        model = card["model"]
        if card["code"].startswith("未识别 #"):
            heading = f"未识别设备 #{card['code'].split('#')[-1]}"
        elif card["status"].startswith("未登记"):
            heading = f"未知设备 ({model})"
        else:
            heading = f"{model}（{card['code']}）"
        self.data = SimpleNamespace(
            heading=heading, code=card["code"], model=model, role=card["role"],
            role_key=None, address=card["address"], status=card["status"],
        )

    def is_checked(self):
        return self.key in self.owner.session._selected

    def set_checked(self, checked, emit=True):
        if checked and self.checkable:
            self.owner.session._selected.add(self.key)
        elif not checked:
            self.owner.session._selected.discard(self.key)
        self.owner.session._selection_error = ""
        self.owner.session._refresh()


class _StatusView:
    def __init__(self, session):
        self._session = session

    def text(self):
        return self._session.discovery_state()["status"]

    def isVisible(self):
        return bool(self.text())


class _SessionPanelView:
    """测试断言适配器：所有事实都来自 DiscoverySession，不含旧面板实现。"""

    quick_view = True

    def __init__(self, session):
        self.session = session
        self.status_label = _StatusView(session)

    @property
    def scanner_factory(self):
        return self.session.scanner_factory

    @scanner_factory.setter
    def scanner_factory(self, value):
        self.session.scanner_factory = value

    @property
    def worker(self):
        return self.session.worker

    @property
    def _flow(self):
        return self.session._flow

    @property
    def _pending_outcome(self):
        return self.session._flow.pending

    def _sync_status(self):
        pass

    def request_scan(self):
        session = self.session
        if (not session._closed and session.worker is None
                and session._flow.can_scan):
            session._start_scan()

    def clear_results(self):
        self.session.clear()
        self._sync_status()

    def cancel_scan(self):
        self.session.cancel_scan()
        self._sync_status()

    def shutdown(self):
        result = self.session.shutdown()
        self._sync_status()
        return result

    def phase(self):
        return self.session.phase()

    def is_scanning(self):
        return self.session.discovery_state()["scanning"]

    def is_interactive(self):
        return self.session.phase() is DiscoveryPhase.INTERACTIVE

    def box_state(self):
        if self.session.phase() in (DiscoveryPhase.SCANNING, DiscoveryPhase.RESULT_PENDING):
            return "busy"
        return "results" if self.session.discovery_state()["hasResults"] else "idle"

    def cards(self):
        return [_SessionCardView(self, card) for card in self.session.dealCards]

    def card_count(self):
        return self.session.rowCount()

    def card_headings(self):
        return [card.data.heading for card in self.cards()]

    def card_for(self, heading):
        return next(card for card in self.cards() if card.data.heading == heading)

    def card_checked(self, heading):
        return self.card_for(heading).is_checked()

    def set_card_checked(self, heading, checked):
        self.card_for(heading).set_checked(checked)

    def card_status(self, heading):
        return self.card_for(heading).status

    def card_tooltip(self, heading):
        return self.card_for(heading).detail

    def has_selectable_devices(self):
        return self.session.discovery_state()["selectable"]

    def all_selectable_selected(self):
        return self.session.discovery_state()["allSelected"]

    def selected_assignments(self):
        return self.session.selected_assignments()

    def show_message(self, message):
        self.session.show_message(message)
        self._sync_status()

    def restore_scan_result_status(self):
        self.session.restore_scan_result_status()
        self._sync_status()


class _SessionWizard(QObject):
    page = "discovery"
    motionEnabled = True

    def write_block_reason(self):
        return ""

    def apply_discovery(self, devices, *, simulated):
        return ""

    def returnToWelcome(self):
        pass


class DiscoverySessionTestCase(unittest.TestCase):
    default_factory = staticmethod(scanner_factory)

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_panel(self, factory=None, size=None):
        session = DiscoverySession(_SessionWizard(), factory or self.default_factory)
        panel = _SessionPanelView(session)
        self.addCleanup(session.shutdown)
        return panel

    def finish_scan(self, panel):
        panel.session.waitCycleFinished()
        panel.session.dealFinished()
        self.app.processEvents()
        panel._sync_status()

    def run_scan(self, panel):
        panel.request_scan()
        self.assertIsNotNone(panel.worker)
        panel.worker.wait(5000)
        self.app.processEvents()
        self.app.processEvents()
        self.finish_scan(panel)
        return panel


class DiscoveryHostTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def finish_scan(self, panel):
        self.app.processEvents()
        self.app.processEvents()
        panel.session.waitCycleFinished()
        from time import monotonic
        deadline = monotonic() + 5
        while panel.session.phase().value != "interactive" and monotonic() < deadline:
            QTest.qWait(20)
            self.app.processEvents()
        panel._sync_status()

    def run_scan(self, panel):
        panel.request_scan()
        self.assertIsNotNone(panel.worker)
        panel.worker.wait(5000)
        self.app.processEvents()
        self.app.processEvents()
        self.finish_scan(panel)
        return panel

    def make_page(self, config=None):
        config = config if config is not None else {"test_frequencies": [1.0], "instruments": {"power_supplies": {}}}
        page = TestConfigurationPage(config)
        power_page = PowerConfigurationHost(config)
        page.device_selection_finished.connect(
            lambda _result, _message: power_page.apply_device_bindings(page.device_bindings)
        )
        session = ConfigurationSession(page)
        connection = DiscoveryHost(session, scanner_factory=scanner_factory)
        session.attach_discovery_panel(connection.status_port)
        connection.resize(1200, 900)
        page.show()
        power_page.show()
        connection.show()
        self.app.processEvents()
        self.connection = connection
        self.power_page = power_page
        self.panel = _SessionPanelView(connection.discovery)
        self.addCleanup(_destroy_widgets, connection, page, power_page)
        return page
