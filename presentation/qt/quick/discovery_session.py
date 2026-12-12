"""Independent device-discovery state and queued scan delivery."""

from PySide6.QtCore import Property, QUrl, Slot

from time import monotonic

from application.ports.device_discovery import DEMO_SUBNET, SCAN_MODE_SIMULATED

from ..discovery_model import (
    SCAN_MODE_CHOICES,
    card_model,
    card_status_text,
    device_applicable,
    order_devices_for_cards,
    role_label,
    subnet_from_address,
)
from ..discovery_worker import DiscoveryWorker
from ..instrument_card_model import device_code, instrument_picture_path
from ..scan_card_scene import WAIT_CYCLE_MS
from .discovery import DeviceListModel


class DiscoverySession(DeviceListModel):
    def __init__(self, wizard, scanner_factory):
        super().__init__(wizard)
        self.wizard = wizard
        self.scanner_factory = scanner_factory
        self.worker = None
        self._generation = 0
        self._visible_scan = False
        self._subnet = DEMO_SUBNET
        self._mode = 0
        self._status = ""
        self._selection_error = ""
        self._devices = {}
        self._selected = set()
        self._simulated = True
        #: 扫描结论先挂在这里，等等待牌堆至少完整走完一轮再换进结果区：与 Widgets 的
        #: ``WAIT_FOR_FULL_CYCLE`` 同一条产品规则，发牌不会从半开的扇形里突然开始。
        self._pending_result = None
        self._wait_cycle_seen = False
        self._scan_started = 0.0
        self._scan_mode = SCAN_MODE_SIMULATED

    def discovery_state(self):
        applicable = self._applicable_keys()
        return {
            "subnet": self._subnet, "mode": self._mode,
            "hint": ("模拟数据仅用于离线演示：结果不会写入设备表，也不能用于真实测量。"
                     if self._mode == 0
                     else "将向网段内每个地址发送一条 *IDN? 只读查询；不会改变仪器状态。"),
            "status": self._selection_error or self._status, "scanning": self._visible_scan,
            "editable": not self.wizard.write_block_reason(),
            "ready": self.worker is None, "selectable": bool(applicable),
            "allSelected": bool(applicable) and self._selected == applicable,
            "selected": bool(self._selected), "hasResults": bool(self._devices),
        }

    @Property("QVariantList", notify=DeviceListModel.changed)
    def selectedCards(self):
        cards = []
        for key, label, description, address, status, _, picture, selectable, _ in self._rows:
            if key in self._selected:
                device = self._devices[key]
                model, _, role_label_text = description.partition(" · ")
                cards.append({
                    "key": key,
                    "label": label,
                    "role": device.role,
                    "supply": device.supply_id or "",
                    "picture": picture,
                    "model": model,
                    "roleLabel": role_label_text,
                    "address": address,
                    "status": status,
                    "selectable": selectable,
                })
        return cards

    def _applicable_keys(self):
        return {key for key, device in self._devices.items() if device_applicable(device)}

    def reset(self, addresses=()):
        self.clear()
        subnets = (subnet_from_address(address) for address in addresses)
        self._subnet = next((subnet for subnet in subnets if subnet), DEMO_SUBNET)
        self.changed.emit()

    def clear(self):
        self._generation += 1
        self._visible_scan = False
        self._devices.clear()
        self._selected.clear()
        self._status = ""
        self._selection_error = ""
        self._pending_result = None
        self._wait_cycle_seen = False
        self._scan_started = 0.0
        self.cancel()
        self.replace_rows([])

    def cancel(self):
        if self.worker is not None:
            self.worker.cancel_event.set()
            self.worker.requestInterruption()

    def shutdown(self):
        self.clear()
        worker = self.worker
        if worker is not None and not worker.wait(3000):
            return False
        return True

    @Property("QVariantList", notify=DeviceListModel.changed)
    def dealCards(self):
        """发牌画面要用的卡片事实：与 ``DeviceDiscovery.qml`` 的卡片委托同源。"""
        cards = []
        for row in self._rows:
            key, code, description, address, status, detail, picture, selectable, selected = row
            model, _, role = description.partition(" · ")
            cards.append({
                "key": key, "code": code, "model": model, "role": role,
                "address": address, "status": status, "detail": detail,
                "picture": picture, "selected": selected, "selectable": selectable,
            })
        return cards

    @Slot(str)
    def editSubnet(self, text):
        if self.wizard.page == "discovery" and self.worker is None:
            self._subnet = text
            self.changed.emit()

    @Slot(int)
    def chooseMode(self, index):
        if self.wizard.page == "discovery" and self.worker is None and 0 <= index < len(SCAN_MODE_CHOICES):
            self._mode = index
            self.changed.emit()

    @Slot(str, bool)
    def select(self, key, checked):
        if (self.wizard.page != "discovery" or self.wizard.write_block_reason()
                or key not in self._applicable_keys()):
            return
        if checked:
            self._selected.add(key)
        else:
            self._selected.discard(key)
        self._selection_error = ""
        self._refresh()

    @Slot(str)
    def request(self, action):
        if self.wizard.page != "discovery":
            return
        if action == "scan" and self.worker is None:
            self._start_scan()
        elif action == "stop":
            self.cancel()
        elif action == "clear":
            self.clear()
        elif action == "all" and not self.wizard.write_block_reason():
            self._selected = self._applicable_keys()
            self._selection_error = ""
            self._refresh()
        elif action == "apply" and self._selected:
            devices = [device for key, device in self._devices.items() if key in self._selected]
            self._selection_error = self.wizard.apply_discovery(devices, simulated=self._simulated)
            self.changed.emit()
        elif action == "welcome":
            self.wizard.returnToWelcome()

    def _start_scan(self):
        self.clear()
        mode = SCAN_MODE_CHOICES[self._mode][0]
        worker = DiscoveryWorker(self.scanner_factory, self._subnet.strip(), mode, self,
                                 token=self._generation)
        worker.progress.connect(self._progress)
        worker.completed.connect(self._completed)
        worker.failed.connect(self._failed)
        worker.cancelled.connect(self._cancelled)
        worker.finished.connect(self._finished)
        self.worker = worker
        self._visible_scan = True
        self._scan_mode = mode
        self._scan_started = monotonic()
        self._pending_result = None
        self._wait_cycle_seen = False
        #: 扫描期间状态行写的是“正在查找设备 … 192.168.1.0/24”，与 Widgets 的
        #: ``LOADING_TEXT`` 加上本次网段一模一样：两端在等待牌堆下面看到的是同一句话。
        self._status = f"正在查找设备 … {self._subnet.strip()}"
        self.changed.emit()
        try:
            worker.start()
        except (RuntimeError, OSError):
            self.worker = None
            worker.deleteLater()
            self._set_outcome("无法启动扫描线程，请重试")

    def _current(self):
        worker = self.sender()
        return worker is not None and worker is self.worker and worker.token == self._generation

    @Slot(int, int)
    def _progress(self, done, total):
        if self._current():
            #: 与 Widgets 的 ``LOADING_TEXT`` 同一条进度写法（省略号前后都有空格）。
            self._status = f"正在查找设备 … {done}/{total}"
            self.changed.emit()

    @Slot(object)
    def _completed(self, result):
        if not self._current():
            return
        if self.worker.cancel_event.is_set():
            self._pending_result = None
            self._set_outcome("扫描已取消")
            return
        # 先挂起结论：等待牌堆至少完整走完一轮再换进结果区（与 Widgets 同一条规则）。
        self._pending_result = result
        self._maybe_finish_scan()

    @Slot()
    def waitCycleFinished(self):
        """等待牌堆一整轮走完（牌堆复原）：这时才允许把挂起的结论换进页面。"""
        self._wait_cycle_seen = True
        self._maybe_finish_scan()

    @Slot()
    def finishPendingScan(self):
        """动效关闭或页面离开：不再等牌堆周期，结论立即落位。"""
        self._wait_cycle_seen = True
        self._maybe_finish_scan()

    def _maybe_finish_scan(self):
        result = self._pending_result
        if result is None:
            return
        elapsed = monotonic() - self._scan_started
        # 动效关闭时与 ``quick_view`` 一样不等周期；扫描本身已经超过一轮也直接落位。
        if (self.wizard.motionEnabled and not self._wait_cycle_seen
                and elapsed < WAIT_CYCLE_MS / 1000.0):
            return
        self._pending_result = None
        self._apply_result(result)

    def _apply_result(self, result):
        self._simulated = getattr(result, "mode", self._scan_mode) == SCAN_MODE_SIMULATED
        self._devices.clear()
        for device in order_devices_for_cards(result.devices):
            identity = device.identity.device_key if device.identity is not None else ""
            key = f"{self._generation}:{identity}:{device.ip}:{device.port}"
            self._devices[key] = device
        messages = [*result.failures, *getattr(result, "notices", ())]
        if not self._devices:
            messages.insert(0, "未发现设备，可调整网段或扫描方式后重新查找")
        self._set_outcome("；".join(messages))

    @Slot(str)
    def _failed(self, message):
        if self._current():
            self._pending_result = None
            self._set_outcome(message)

    @Slot()
    def _cancelled(self):
        if self._current():
            self._pending_result = None
            self._set_outcome("扫描已取消")

    @Slot()
    def _finished(self):
        worker = self.sender()
        if worker is self.worker:
            self.worker = None
            # 结论还在等牌堆走完一轮时，牌堆必须继续转；落位那一步会把扫描状态收回。
            if self._pending_result is None:
                self._visible_scan = False
            self.changed.emit()
        worker.deleteLater()

    def _set_outcome(self, message):
        self._status = message
        self._visible_scan = False
        self._refresh()

    def _refresh(self):
        rows = []
        for index, (key, device) in enumerate(self._devices.items(), 1):
            code, detail = device_code(device, index)
            model = card_model(device)
            picture = instrument_picture_path(device.role or "", model)
            rows.append((key, code, " · ".join(filter(None, (model, role_label(device.role)))),
                         device.ip, card_status_text(device), detail,
                         QUrl.fromLocalFile(str(picture)) if picture else QUrl(),
                         device_applicable(device), key in self._selected))
        self.replace_rows(rows)
