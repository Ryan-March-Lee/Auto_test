"""发现页发牌的门禁：结果落位的那一帧不能先画出完整结果画面。

真实窗口里，扫描结论落位（``hasResults`` 变真）会让标题、页头与真实卡片在同一次
事件循环里改版面。发牌覆盖层要按卡片此刻的矩形取落点：正常路径下委托随模型重置
同步就位，因此 ``DeviceDiscovery.qml`` 在**同一轮事件**里就把发牌接过去；只有委托
还没建好时才进入 ``dealPending``（先藏起真实卡片、状态行与动作行），等
``Qt.callLater`` 再启动。

没有这道门禁时，真实卡片会按 ``opacity: 1`` 先画一帧完整结果画面，下一次事件循环
才被发牌覆盖。首次进入程序时卡片委托与位图要现建，这一帧明显可见，看上去就是
“闪一下发牌后的界面”。下面用最小表单桩在离屏平台上核对这条时序。
"""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import Property, QCoreApplication, QEvent, Slot
from PySide6.QtWidgets import QApplication

from presentation.qt.quick.discovery import DeviceListModel
from tests.support.qml_test_host import QmlTestHost
from tests.support.quick_controls import quick_control
from tests.support.quick_stage_rail import wait_for_quick

ROWS = (
    ("k1", "D1", "DP8B1519 · 电源", "192.168.1.10", "可应用", "detail", "", True, False,
     False, "", "", ""),
    ("k2", "D2", "DP8B0885 · 电源", "192.168.1.11", "可应用", "detail", "", True, False,
     False, "", "", ""),
)
CARDS = [
    {
        "key": key, "code": code, "model": description.split(" · ")[0],
        "role": description.split(" · ")[1], "address": address, "status": status,
        "detail": detail, "picture": picture, "selected": selected,
        "selectable": selectable, "registrable": registrable,
        "modelSupportStatus": model_status, "modelSupportReason": model_reason,
        "modelSupportText": model_text,
    }
    for (key, code, description, address, status, detail, picture, selectable,
         selected, registrable, model_status, model_reason, model_text) in ROWS
]


class DealFormStub(DeviceListModel):
    """只提供 ``DeviceDiscovery.qml`` 读取的属性与槽，不跑扫描。"""

    def __init__(self):
        super().__init__(None)
        self._state = {
            "subnet": "192.168.1.0/24", "mode": 0, "ready": True, "scanning": False,
            "hasResults": False, "editable": True, "selectable": False,
            "selected": False, "allSelected": False, "status": "", "hint": "",
        }
        self._cards = []

    def discovery_state(self):
        return dict(self._state)

    def land_results(self):
        self._cards = [dict(card) for card in CARDS]
        self.replace_rows(list(ROWS))
        self._state.update(hasResults=True, scanning=False, selectable=True,
                           status="")
        self.changed.emit()

    def clear_results(self):
        self._cards = []
        self.replace_rows([])
        self._state.update(hasResults=False, selectable=False, selected=False,
                           allSelected=False)
        self.changed.emit()

    @Property("QVariantList", notify=DeviceListModel.changed)
    def dealCards(self):
        return [dict(card) for card in self._cards]

    @Slot(str)
    def editSubnet(self, text):
        pass

    @Slot(int)
    def chooseMode(self, index):
        pass

    @Slot(str, bool)
    def select(self, key, checked):
        pass

    @Slot(str)
    def request(self, action):
        if action == "clear":
            self.clear_results()

    @Slot()
    def waitCycleFinished(self):
        pass

    @Slot()
    def finishPendingScan(self):
        pass


class SlowLayoutFormStub(DealFormStub):
    """``dealCards`` 里多一张没有对应委托的卡：发牌必须先等版面就位。"""

    @Property("QVariantList", notify=DeviceListModel.changed)
    def dealCards(self):
        cards = [dict(card) for card in self._cards]
        if cards:
            ghost = dict(cards[0])
            ghost["key"] = "ghost"
            cards.append(ghost)
        return cards


class DiscoveryDealGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.hosts = []
        self.addCleanup(self.release_hosts)

    def release_hosts(self):
        for host in self.hosts:
            host.close()
            host.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def mount(self, form=None):
        host = QmlTestHost()
        self.hosts.append(host)
        self.form = form or DealFormStub()
        host.resize(1280, 820)
        host.load_component("DeviceDiscovery.qml", {"form": self.form})
        for _ in range(10):
            self.app.processEvents()
        self.assertEqual(host.status(), QmlTestHost.Status.Ready, host.errors())
        self.host = host
        return host.rootObject()

    def wait_for_deal(self, root):
        self.assertTrue(wait_for_quick(lambda: root.property("dealRunning"), 3000))
        self.assertTrue(wait_for_quick(lambda: not root.property("dealRunning"), 5000))

    def test_results_hand_over_to_the_deal_in_the_same_turn(self):
        root = self.mount()
        self.form.land_results()
        # 还没处理任何 callLater / 绘制：发牌已经接管，真实卡片与动作行都已藏起来。
        self.assertTrue(root.property("dealRunning"))
        self.assertFalse(root.property("dealPending"))
        self.assertEqual(root.cardOpacity(0), 0)
        self.assertEqual(quick_control(self.host, "discoveryActionsRow").opacity(), 0)
        self.assertFalse(quick_control(self.host, "discoveryStatus").isVisible())

        self.assertTrue(wait_for_quick(lambda: not root.property("dealRunning"), 5000))
        self.assertEqual(quick_control(self.host, "discovered_k1").opacity(), 1)
        self.assertEqual(quick_control(self.host, "discoveryActionsRow").opacity(), 1)

    def test_fallback_pending_hides_cards_until_the_layout_is_ready(self):
        root = self.mount(SlowLayoutFormStub())
        self.form.land_results()
        # 委托还没凑齐：同一轮里先进入 dealPending，画面与发牌中一样是空的。
        self.assertFalse(root.property("dealRunning"))
        self.assertTrue(root.property("dealPending"))
        self.assertEqual(root.cardOpacity(0), 0)
        self.assertEqual(quick_control(self.host, "discoveryActionsRow").opacity(), 0)

        self.assertTrue(wait_for_quick(lambda: root.property("dealRunning"), 3000))
        self.assertFalse(root.property("dealPending"))
        self.assertEqual(root.cardOpacity(0), 0)
        self.assertTrue(wait_for_quick(lambda: not root.property("dealRunning"), 5000))
        self.assertEqual(quick_control(self.host, "discovered_k1").opacity(), 1)

    def test_motion_disabled_shows_results_without_a_deal(self):
        root = self.mount()
        root.setProperty("motionEnabled", False)

        self.form.land_results()
        self.assertFalse(root.property("dealPending"))
        self.assertFalse(root.property("dealRunning"))
        self.assertEqual(root.cardOpacity(0), 1)
        self.app.processEvents()
        self.assertEqual(quick_control(self.host, "discovered_k1").opacity(), 1)

    def test_rescanning_after_clearing_replays_the_deal_and_ends_visible(self):
        root = self.mount()
        self.form.land_results()
        self.wait_for_deal(root)
        self.assertEqual(quick_control(self.host, "discovered_k1").opacity(), 1)

        self.form.clear_results()
        self.app.processEvents()
        self.assertEqual(root.cardOpacity(0), 0)
        self.assertFalse(root.property("dealRunning"))

        self.form.land_results()
        self.assertTrue(root.property("dealRunning"))
        self.assertEqual(root.cardOpacity(0), 0)
        self.wait_for_deal(root)
        self.assertEqual(quick_control(self.host, "discovered_k1").opacity(), 1)

    def test_return_keeps_scan_chrome_hidden_until_the_cards_finish(self):
        root = self.mount()
        self.form.land_results()
        self.wait_for_deal(root)
        title = quick_control(self.host, "discoveryTitle")
        controls = [quick_control(self.host, name) for name in (
            "discoveryTitle", "scanSubnetInput", "discoveryScanHint",
            "discoveryWelcome", "discoveryScanStage",
        )]
        self.assertFalse(title.isVisible())
        self.assertTrue(wait_for_quick(lambda: title.opacity() == 1))

        root.requestClear()
        layer = quick_control(self.host, "discoveryDeal")
        self.assertTrue(root.property("returnAnimation"))
        for control in controls:
            self.assertFalse(control.isVisible(), control.objectName())
        self.assertTrue(wait_for_quick(lambda: layer.property("running")))
        layer.freeze(0)
        self.assertEqual(layer.property("cardCount"), 2)
        for control in controls:
            self.assertFalse(control.isVisible(), control.objectName())

        layer.finishNow()
        self.assertFalse(root.property("returnAnimation"))
        for control in controls:
            self.assertTrue(control.isVisible(), control.objectName())
        self.assertEqual(title.opacity(), 1)


if __name__ == "__main__":
    unittest.main()
