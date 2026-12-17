"""Independent device-discovery state and queued scan delivery.

流程位置见 ``discovery_flow``：阶段、转移表、挂起结论与“等待牌堆完整一轮”的规则都在
那份共享流程里；本模块只把扫描线程、QML 事件与结果投影接进去，不再维护第二套等待判断。
"""

from PySide6.QtCore import Property, QUrl, Slot

from application.ports.device_discovery import DEMO_SUBNET, SCAN_MODE_SIMULATED
from domain.instruments.models import POWER_SUPPLY_ROLE

from ..discovery_flow import DiscoveryFlow, DiscoveryPhase
from ..discovery_model import (
    SCAN_MODE_CHOICES,
    card_model,
    card_status_text,
    card_tooltip,
    device_applicable,
    order_devices_for_cards,
    role_label,
    subnet_from_address,
)
from ..discovery_worker import DiscoveryWorker
from ..instrument_card_model import device_code, instrument_picture_path
from .discovery import DeviceListModel


class DiscoverySession(DeviceListModel):
    def __init__(self, wizard, scanner_factory):
        super().__init__(wizard)
        self.wizard = wizard
        self.scanner_factory = scanner_factory
        self.worker = None
        self._generation = 0
        self._subnet = DEMO_SUBNET
        self._mode = 0
        self._status = ""
        self._selection_error = ""
        self._devices = {}
        self._visitor_numbers = {}
        self._selected = set()
        self._simulated = True
        self._scan_mode = SCAN_MODE_SIMULATED
        self._closed = False
        self._scan_result_status = ""
        #: 与 Widgets 面板同一份发现流程：阶段、挂起结论与等待牌堆周期都由
        #: :class:`~presentation.qt.discovery_flow.DiscoveryFlow` 决定。QML 的动效开关
        #: 在每次判定时读取，切换动效后无需重建流程。
        self._flow = DiscoveryFlow(motion_enabled=lambda: self.wizard.motionEnabled)

    def phase(self) -> DiscoveryPhase:
        """发现页的流程状态；测试按它复现一次查找（阶段规则只来自共享流程）。"""
        return self._flow.phase

    def discovery_state(self):
        applicable = self._applicable_keys()
        return {
            "subnet": self._subnet, "mode": self._mode,
            "hint": ("模拟数据仅用于离线演示：结果不会写入设备表，也不能用于真实测量。"
                     if self._mode == 0
                     else "将向网段内每个地址发送一条 *IDN? 只读查询；不会改变仪器状态。"),
            "status": self._selection_error or self._status, "scanning": self._flow.is_waiting,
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

    @property
    def simulated(self) -> bool:
        return self._simulated

    def selected_items(self):
        return [(key, self._devices[key]) for key in self._devices if key in self._selected]

    def selected_devices(self):
        return [device for _key, device in self.selected_items()]

    def select_all_devices(self) -> None:
        if self._closed:
            return
        self._selected = self._applicable_keys()
        self._selection_error = ""
        self._refresh()

    def selected_assignments(self):
        """把当前勾选结果转成绑定命令快照；角色与身份规则与原面板一致。"""
        assignments = []
        problems = []
        used_roles = {}
        for _key, device in self.selected_items():
            if not device.has_identity:
                problems.append(
                    f"{device.ip}:{device.port} 无法识别身份，不能应用；请检查设备响应后重试"
                )
                continue
            role_value = device.role
            if not role_value:
                problems.append(
                    f"{device.display_name} 在设备表中没有登记测试角色，不能应用"
                )
                continue
            if role_value != POWER_SUPPLY_ROLE:
                if role_value in used_roles:
                    problems.append(
                        f"角色 {role_label(role_value)} 被重复选择："
                        f"{used_roles[role_value]} 与 {device.display_name}"
                    )
                    continue
                used_roles[role_value] = device.display_name
            elif not device.supply_id:
                problems.append(
                    f"{device.display_name} 在设备表里还没有缩写设备码（supply_id），"
                    "没有可写的电源引用；请先保存一次设备表补上缩写设备码后重新扫描"
                )
                continue
            identity = device.identity
            assignments.append(
                {
                    "role": role_value,
                    "label": device.label,
                    "supply_id": device.supply_id,
                    "address": device.visa_address,
                    "vendor": identity.vendor,
                    "model": identity.model,
                    "full_code": identity.full_code,
                    "device_key": identity.device_key,
                    "ip": device.ip,
                    "port": device.port,
                    "known": device.is_known,
                    "simulated": self._simulated,
                }
            )
        return assignments, problems

    def show_message(self, message: str) -> None:
        if not self._closed:
            self._selection_error = message
            self._refresh()

    def restore_scan_result_status(self) -> None:
        self._selection_error = ""
        self._status = self._scan_result_status
        self._refresh()

    def reset(self, addresses=()):
        self.clear()
        subnets = (subnet_from_address(address) for address in addresses)
        self._subnet = next((subnet for subnet in subnets if subnet), DEMO_SUBNET)
        self.changed.emit()

    def clear(self):
        self._generation += 1
        self._devices.clear()
        self._visitor_numbers.clear()
        self._selected.clear()
        self._status = ""
        self._selection_error = ""
        self.cancel()
        # 挂起结论与等待周期都属于本次查找：先让流程回到 IDLE，再刷新模型；这样
        # ``changed`` 到达 QML 时 ``scanning`` 已经是 false，牌堆不会停在等待态。
        self._flow.reset(outcome="results-cleared")
        self.replace_rows([])

    def cancel(self):
        if self.worker is not None:
            self.worker.cancel_event.set()
            self.worker.requestInterruption()
            scanner = getattr(self.worker, "scanner", None)
            request_cancel = getattr(scanner, "request_cancel", None)
            if callable(request_cancel):
                request_cancel()

    def shutdown(self):
        self._closed = True
        if self._flow.phase is not DiscoveryPhase.CLOSED:
            self.clear()
            self._flow.close(outcome="closed")
        worker = self.worker
        if worker is None:
            return True
        if worker.isRunning() and not worker.wait(3000):
            return False
        self.worker = None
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
        if action == "scan" and not self._closed and self.worker is None and self._flow.can_scan:
            self._start_scan()
        elif action == "stop":
            self._cancel_scan()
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

    def _cancel_scan(self):
        """取消本次查找：丢弃挂起结论并回到 IDLE，迟到的扫描信号按代次作废。

        与 Widgets 的 ``cancel_scan`` 同一条路径：流程还允许取消时，清空本次结果
        （代次递增、协作停止线程、流程 ``reset``）再写取消说明；等待牌堆已经收拢、
        结果还没落位时也在这里一并丢弃，不会随后又发牌。
        """
        if not self._flow.can_cancel:
            return
        self.clear()
        self._set_outcome("扫描已取消")

    def cancel_scan(self):
        self._cancel_scan()

    def _start_scan(self):
        if self._closed:
            return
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
        self._scan_mode = mode
        self._flow.begin_scan()
        #: 扫描期间状态行写的是“正在查找设备 … 192.168.1.0/24”，与 Widgets 的
        #: ``LOADING_TEXT`` 加上本次网段一模一样：两端在等待牌堆下面看到的是同一句话。
        self._status = f"正在查找设备 … {self._subnet.strip()}"
        self.changed.emit()
        try:
            worker.start()
        except (RuntimeError, OSError):
            self.worker = None
            worker.deleteLater()
            self._flow.reset(outcome="scan-start-failed")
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
            self._flow.reset(outcome="scan-cancelled")
            self._set_outcome("扫描已取消")
            return
        # 结论交给共享流程挂起：等待牌堆至少完整走完一轮再换进结果区，与 Widgets 同一条规则。
        self._hold("completed", result)

    @Slot()
    def waitCycleFinished(self):
        """等待牌堆一整轮走完（牌堆复原）：这时才允许把挂起的结论换进页面。"""
        if self._flow.wait_cycle_completed():
            self._consume()

    @Slot()
    def finishPendingScan(self):
        """动效关闭或页面离开：不再等牌堆周期，结论立即落位。"""
        if self._flow.finish_wait():
            self._consume()

    @Slot()
    def dealFinished(self):
        """QML 的发牌覆盖层翻完最后一张：流程这时才进入可交互。"""
        if self._flow.phase is DiscoveryPhase.DEALING:
            self._flow.set_phase(DiscoveryPhase.INTERACTIVE, outcome="deal-finished")
            self.changed.emit()

    def _hold(self, kind, payload):
        """把扫描结论交给流程挂起；流程按统一策略返回现在是否允许直接落位。"""
        if self._flow.hold(kind, payload):
            self._consume()

    def _consume(self):
        """消费一次挂起结论：成功结果进发牌 / 空结果，失败与取消回 ``IDLE``。"""
        pending = self._flow.take_outcome()
        if pending is None:
            return
        kind, payload = pending
        if kind == "completed":
            self._apply_result(payload)
            return
        self._flow.set_phase(DiscoveryPhase.IDLE, outcome=kind)
        self._set_outcome(payload if kind == "failed" else "扫描已取消")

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
            self._flow.set_phase(DiscoveryPhase.IDLE, outcome="completed-empty")
            self._set_outcome("；".join(messages))
            return
        # 与面板的 ``quick_view`` 路径一致：结果一落位就进入 DEALING；QML 的发牌
        # 覆盖层播完后由 :meth:`dealFinished` 推进到 INTERACTIVE。动效关闭时没有
        # 发牌画面，直接进入可交互。
        self._flow.set_phase(DiscoveryPhase.DEALING, outcome="completed")
        if not self.wizard.motionEnabled:
            self._flow.set_phase(DiscoveryPhase.INTERACTIVE, outcome="completed")
        self._set_outcome("；".join(messages))
        self._scan_result_status = self._status

    @Slot(str)
    def _failed(self, message):
        if self._current():
            self._hold("failed", message)

    @Slot()
    def _cancelled(self):
        if self._current():
            self._hold("cancelled", None)

    @Slot()
    def _finished(self):
        worker = self.sender()
        if worker is self.worker:
            self.worker = None
            # 结论还在等牌堆走完一轮时，``is_waiting`` 仍为真、牌堆继续转；落位那一步
            # 会把扫描状态收回。
            self.changed.emit()
        worker.deleteLater()

    def _set_outcome(self, message):
        self._status = message
        self._refresh()

    def _visitor_index(self, device):
        key = (str(getattr(device, "ip", "") or ""), int(getattr(device, "port", 0) or 0))
        number = self._visitor_numbers.get(key)
        if number is None:
            number = len(self._visitor_numbers) + 1
            self._visitor_numbers[key] = number
        return number

    def _refresh(self):
        rows = []
        for key, device in self._devices.items():
            visitor_index = 0
            if not device.has_identity or device.is_unidentified:
                visitor_index = self._visitor_index(device)
            code, detail = device_code(device, visitor_index)
            model = card_model(device)
            picture = instrument_picture_path(device.role or "", model)
            rows.append((key, code, " · ".join(filter(None, (model, role_label(device.role)))),
                         device.ip, card_status_text(device), card_tooltip(device, detail),
                         QUrl.fromLocalFile(str(picture)) if picture else QUrl(),
                         device_applicable(device), key in self._selected))
        self.replace_rows(rows)
