"""Independent device-discovery state and queued scan delivery.

流程位置见 ``discovery_flow``：阶段、转移表、挂起结论与“等待牌堆完整一轮”的规则都在
那份共享流程里；本模块只把扫描线程、QML 事件与结果投影接进去，不再维护第二套等待判断。
"""

from dataclasses import dataclass, is_dataclass, replace

from PySide6.QtCore import Property, QUrl, Signal, Slot

from application.dto.device_registration import (
    DeviceRegistrationLookupStatus,
    DeviceRegistrationRequest,
    DeviceRegistrationResult,
)
from application.ports.device_discovery import (
    DEMO_SUBNET,
    SCAN_MODE_NETWORK,
    SCAN_MODE_SIMULATED,
)
from application.ports.device_registration import (
    DeviceRegistrationRejected,
    DeviceRegistrationUnconfirmed,
)
from domain.instruments.models import (
    DEVICE_ROLES,
    DeviceStatus,
    Instrument,
    POWER_SUPPLY_ROLE,
    InstrumentEndpoint,
)
from domain.instruments.labels import generate_instrument_label

from ..background_task import BackgroundTaskRunner
from ..discovery_flow import DiscoveryFlow, DiscoveryPhase
from ..discovery_model import (
    ROLE_LABELS,
    SCAN_MODE_CHOICES,
    card_model,
    card_status_text,
    card_tooltip,
    device_applicable,
    device_registrable,
    model_support_text,
    order_devices_for_cards,
    role_label,
    subnet_from_address,
)
from ..discovery_worker import DiscoveryWorker
from ..instrument_card_model import device_code, instrument_picture_path
from ..window_close import ShutdownFailure
from .discovery import DeviceListModel


def _dto_support_fields(status, reason):
    status_text = str(getattr(status, "value", status) or "")
    reason_text = str(getattr(reason, "value", reason) or "")
    return status_text, reason_text, model_support_text(status_text, reason_text)


def _with_registration_facts(device, role, label):
    changes = {
        "registered": True,
        "known_role": role,
        "known_label": label or None,
    }
    if is_dataclass(device):
        return replace(device, **changes)
    values = dict(vars(device))
    values.update(changes)
    return type(device)(**values)


@dataclass(frozen=True)
class _RegistrationTask:
    """一次登记任务的不可变快照：回调失效后仍保留供只读核盘。"""

    session_generation: int
    key: str
    identity: object
    raw_idn: object
    ip: str
    port: object
    source: str
    role: str
    request: DeviceRegistrationRequest
    display_name: str
    runner_generation: int = 0


class DiscoverySession(DeviceListModel):
    registrationChanged = Signal()

    def __init__(self, wizard, scanner_factory, device_registration=None):
        super().__init__(wizard)
        self.wizard = wizard
        self.scanner_factory = scanner_factory
        self.device_registration = (
            device_registration
            if device_registration is not None
            else getattr(wizard, "device_registration", None)
        )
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
        self._runner = BackgroundTaskRunner(self)
        self._registration_task = None
        self._registration_capture = None
        self._registration_error = ""
        self._registration_shutdown_retry = False
        self._registration_shutdown_confirmed = False
        self._registration_shutdown_message = ""
        self._register_key = ""
        self._register_role = ""
        self._model_support = {}
        #: 与 Widgets 面板同一份发现流程：阶段、挂起结论与等待牌堆周期都由
        #: :class:`~presentation.qt.discovery_flow.DiscoveryFlow` 决定。QML 的动效开关
        #: 在每次判定时读取，切换动效后无需重建流程。
        self._flow = DiscoveryFlow(motion_enabled=lambda: self.wizard.motionEnabled)

    def phase(self) -> DiscoveryPhase:
        """发现页的流程状态；测试按它复现一次查找（阶段规则只来自共享流程）。"""
        return self._flow.phase

    @property
    def registration_busy(self) -> bool:
        return self._runner.busy

    @property
    def registration_task_snapshot(self):
        return self._registration_task

    @property
    def registration_shutdown_retry_required(self) -> bool:
        return self._registration_shutdown_retry

    @property
    def registration_shutdown_confirmed(self) -> bool:
        return self._registration_shutdown_confirmed

    @property
    def registration_shutdown_message(self) -> str:
        return self._registration_shutdown_message

    def discovery_state(self):
        applicable = self._applicable_keys()
        busy = self._runner.busy
        interactive = self._flow.phase is DiscoveryPhase.INTERACTIVE
        blocked = bool(self.wizard.write_block_reason())
        return {
            "subnet": self._subnet, "mode": self._mode,
            "hint": ("模拟数据仅用于离线演示：结果不会写入设备表，也不能用于真实测量。"
                     if self._mode == 0
                     else "将向网段内每个地址发送一条 *IDN? 只读查询；不会改变仪器状态。"),
            "status": self._selection_error or self._status, "scanning": self._flow.is_waiting,
            "editable": not blocked and not self._closed and not busy,
            "ready": self.worker is None and not busy,
            "selectable": bool(applicable),
            "allSelected": bool(applicable) and self._selected == applicable,
            "selected": bool(self._selected), "hasResults": bool(self._devices),
            "registering": busy,
            "interactive": interactive,
            "registerAvailable": bool(
                not blocked and not busy and not self._closed
                and self.wizard.page == "discovery" and interactive
            ),
        }

    @Property("QVariantList", notify=DeviceListModel.changed)
    def selectedCards(self):
        cards = []
        for row in self._rows:
            key, label, description, address, status, _, picture, selectable = row[:8]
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

    def _reject_busy_action(self):
        self._selection_error = "设备登记正在进行，请等待完成后再操作"
        self._refresh()

    def select_all_devices(self) -> None:
        if self._closed or self._runner.busy:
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
        if self._runner.busy:
            self._reject_busy_action()
            return
        self.clear()
        subnets = (subnet_from_address(address) for address in addresses)
        self._subnet = next((subnet for subnet in subnets if subnet), DEMO_SUBNET)
        self.changed.emit()

    def clear(self):
        if self._runner.busy:
            self._reject_busy_action()
            return
        self._clear_state()

    def _reset_registration_view(self):
        self._model_support.clear()
        self._register_key = ""
        self._register_role = ""
        self._registration_error = ""

    def _clear_state(self):
        self._generation += 1
        self._devices.clear()
        self._visitor_numbers.clear()
        self._selected.clear()
        self._status = ""
        self._selection_error = ""
        self._reset_registration_view()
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
            self._clear_state()
            self._flow.close(outcome="closed")
        worker = self.worker
        if worker is not None:
            if worker.isRunning() and not worker.wait(3000):
                return ShutdownFailure("设备扫描线程尚未退出；窗口保持打开，请重试关闭")
            self.worker = None
        if self._registration_shutdown_confirmed:
            self._registration_task = None
            self._registration_capture = None
            self._registration_shutdown_retry = False
            self._registration_shutdown_confirmed = False
            return True
        if self._registration_task is not None or self._runner.busy:
            if not self._runner.shutdown(2000):
                self._registration_shutdown_retry = True
                self._registration_shutdown_message = (
                    "设备登记线程未能在关闭期限内停止；窗口保持打开，请稍后重试关闭"
                )
                return ShutdownFailure(self._registration_shutdown_message)
            task = self._registration_task
            if task is not None:
                if task.source == SCAN_MODE_SIMULATED:
                    self._registration_task = None
                    self._registration_capture = None
                    self._registration_shutdown_retry = False
                    return True
                message = self._confirm_registration_disk(task)
                self._registration_shutdown_message = message
                self._registration_shutdown_retry = True
                self._registration_shutdown_confirmed = True
                return ShutdownFailure(message)
        self._registration_shutdown_retry = False
        return True

    def _confirm_registration_disk(self, task):
        if task.source == SCAN_MODE_SIMULATED:
            return "模拟登记只存在于本次扫描结果，没有写入设备表。"
        service = self.device_registration
        capture = self._registration_capture or {}
        result = capture.get("result")
        instrument = getattr(result, "instrument", None)
        label = str(getattr(instrument, "label", "") or "")
        if service is None:
            return (
                "提交结果未确认：无法读取设备表确认登记结果，请勿盲目重试登记，"
                "需先检查设备表；核对后再次关闭窗口。"
            )
        try:
            confirmation = service.lookup(task.request, label=label)
        except (
            DeviceRegistrationRejected,
            DeviceRegistrationUnconfirmed,
            OSError,
            TypeError,
            ValueError,
        ):
            confirmation = None
        status = getattr(confirmation, "status", None)
        found = getattr(getattr(confirmation, "result", None), "instrument", None)
        matched = (
            status == DeviceRegistrationLookupStatus.MATCH
            and found is not None
            and bool(label)
            and found.device_key == task.identity.device_key
            and found.role == task.role
            and found.current_ip == task.ip
            and found.label == label
        )
        if matched:
            return (
                "登记提交核对：设备表当前存在与本次登记任务相符的记录"
                "（仅说明盘面当前匹配，不代表由本次请求写入）；"
                "请核对后再次关闭窗口以释放会话。"
            )
        return (
            "提交结果未确认：设备表当前没有与本次登记任务相符的记录，"
            "请勿盲目重试登记或回滚，需先检查设备表；核对后再次关闭窗口。"
        )

    @Property("QVariantList", notify=DeviceListModel.changed)
    def dealCards(self):
        """发牌画面要用的卡片事实：与 ``DeviceDiscovery.qml`` 的卡片委托同源。"""
        cards = []
        for row in self._rows:
            (
                key, code, description, address, status, detail, picture,
                selectable, selected, registrable,
                support_status, support_reason, support_text,
            ) = row
            model, _, role = description.partition(" · ")
            cards.append({
                "key": key, "code": code, "model": model, "role": role,
                "address": address, "status": status, "detail": detail,
                "picture": picture, "selected": selected, "selectable": selectable,
                "registrable": registrable,
                "modelSupportStatus": support_status,
                "modelSupportReason": support_reason,
                "modelSupportText": support_text,
            })
        return cards

    @Slot(str)
    def editSubnet(self, text):
        if (self.wizard.page == "discovery" and self.worker is None
                and not self._runner.busy and not self._closed):
            self._subnet = text
            self.changed.emit()

    @Slot(int)
    def chooseMode(self, index):
        if (self.wizard.page == "discovery" and self.worker is None
                and not self._runner.busy and not self._closed
                and 0 <= index < len(SCAN_MODE_CHOICES)):
            self._mode = index
            self.changed.emit()

    @Slot(str, bool)
    def select(self, key, checked):
        if self._runner.busy:
            self._reject_busy_action()
            return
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
        if self._runner.busy:
            self._reject_busy_action()
            return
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

    def _registration_context_error(self, key, *, role=None, require_role=False):
        if self._closed:
            return "设备发现页已关闭，不能登记"
        if self.wizard.page != "discovery":
            return "当前不在设备发现页，不能登记"
        if self._flow.phase is not DiscoveryPhase.INTERACTIVE:
            return "当前结果尚不可操作，请等待结果稳定后再登记"
        if self._runner.busy:
            return "设备登记正在进行，请等待完成后再操作"
        if key not in self._devices:
            return "目标设备已不在当前扫描结果中"
        device = self._devices[key]
        if not device.has_identity or device.identity is None:
            return "无法识别设备身份，不能登记"
        if getattr(device, "registered", False):
            return "设备已登记，不能重复登记"
        block_reason = self.wizard.write_block_reason()
        if block_reason:
            return f"当前状态禁止登记：{block_reason}"
        if require_role and (not role or role not in DEVICE_ROLES):
            return "请选择设备类别"
        return ""

    @Property(bool, notify=registrationChanged)
    def registerDialogOpen(self):
        return bool(self._register_key)

    @Property(str, notify=registrationChanged)
    def registerDeviceName(self):
        device = self._devices.get(self._register_key)
        if device is None:
            return ""
        return str(getattr(device, "display_name", "") or device.ip)

    @Property("QVariantList", notify=registrationChanged)
    def registerRoles(self):
        return [
            {"value": role, "label": ROLE_LABELS.get(role, "")}
            for role in DEVICE_ROLES
        ]

    @Property(str, notify=registrationChanged)
    def registerSelectedRole(self):
        return self._register_role

    @Property(str, notify=registrationChanged)
    def registerError(self):
        return self._registration_error

    @Property(bool, notify=registrationChanged)
    def registerConfirmEnabled(self):
        if not self._register_key or not self._register_role:
            return False
        return not self._registration_context_error(
            self._register_key, role=self._register_role, require_role=True
        )

    def _register_support(self):
        return self._model_support.get(self._register_key, ("", "", ""))

    @Property(str, notify=registrationChanged)
    def registerModelSupportStatus(self):
        return self._register_support()[0]

    @Property(str, notify=registrationChanged)
    def registerModelSupportReason(self):
        return self._register_support()[1]

    @Property(str, notify=registrationChanged)
    def registerModelSupportText(self):
        return self._register_support()[2]

    @Slot(str)
    def openRegister(self, key):
        if self._runner.busy:
            self._reject_busy_action()
            return
        error = self._registration_context_error(key)
        if error:
            self._selection_error = error
            self._refresh()
            return
        self._register_key = key
        self._register_role = ""
        self._registration_error = ""
        self._selection_error = ""
        if not getattr(self._devices[key], "registered", False):
            self._model_support.pop(key, None)
        self._refresh()

    @Slot()
    def closeRegister(self):
        if self._runner.busy:
            self._reject_busy_action()
            return
        key = self._register_key
        self._register_key = ""
        self._register_role = ""
        self._registration_error = ""
        if key and key in self._devices and not self._devices[key].registered:
            self._model_support.pop(key, None)
        self._refresh()

    @Slot(str)
    def chooseRegisterRole(self, role):
        if self._runner.busy:
            self._reject_busy_action()
            return
        if not self._register_key:
            self._selection_error = "请先选择要登记的未登记设备"
            self._refresh()
            return
        error = self._registration_context_error(
            self._register_key, role=role, require_role=True
        )
        if error:
            self._registration_error = error
            self._selection_error = error
            self._refresh()
            return
        device = self._devices[self._register_key]
        preview = None
        if self.device_registration is not None:
            try:
                preview = self.device_registration.preview(
                    identity=device.identity, raw_idn=device.idn, role=role
                )
            except (TypeError, ValueError) as error:
                self._registration_error = f"无法预览型号规则：{error}"
                self._selection_error = self._registration_error
                self._refresh()
                return
        if preview is None:
            fields = ("", "", "")
        else:
            fields = _dto_support_fields(
                getattr(preview, "model_support_status", ""),
                getattr(preview, "model_support_reason", ""),
            )
        self._register_role = role
        self._registration_error = ""
        self._selection_error = ""
        self._model_support[self._register_key] = fields
        self._refresh()

    @Slot()
    def confirmRegister(self):
        if self._runner.busy:
            self._registration_error = "设备登记正在进行，请等待完成后再操作"
            self._reject_busy_action()
            return
        key = self._register_key
        role = self._register_role
        error = self._registration_context_error(key, role=role, require_role=True)
        if not key:
            error = "请先选择要登记的未登记设备"
        elif not role or role not in DEVICE_ROLES:
            error = "请选择设备类别"
        if error:
            self._registration_error = error
            self._selection_error = error
            self._refresh()
            return
        if self.device_registration is None:
            self._registration_error = "未配置设备登记服务"
            self._selection_error = self._registration_error
            self._refresh()
            return
        device = self._devices[key]
        request = DeviceRegistrationRequest(
            identity=device.identity,
            raw_idn=device.idn,
            role=role,
            endpoint=InstrumentEndpoint(
                ip=device.ip,
                idn_port=device.port,
                scpi_port=device.port,
                visa_address=getattr(device, "visa_address", None),
            ),
            scan_source=(SCAN_MODE_SIMULATED if self._simulated else SCAN_MODE_NETWORK),
        )
        task = _RegistrationTask(
            session_generation=self._generation,
            key=key,
            identity=device.identity,
            raw_idn=device.idn,
            ip=device.ip,
            port=device.port,
            source=SCAN_MODE_NETWORK if not self._simulated else SCAN_MODE_SIMULATED,
            role=role,
            request=request,
            display_name=str(getattr(device, "display_name", "") or device.ip),
        )
        service = self.device_registration
        capture = {"result": None}

        def work():
            if self._simulated:
                result = self._simulated_registration_result(device, role, request.endpoint)
            else:
                result = service.register(request)
            capture["result"] = result
            return result

        self._registration_task = task
        self._registration_capture = capture
        self._registration_error = ""
        self._selection_error = ""
        generation = self._runner.submit(
            work,
            self._registration_succeeded,
            self._registration_failed,
            self._registration_finished,
        )
        if generation is None:
            if self._registration_task is task:
                self._registration_task = None
                self._registration_capture = None
            self._registration_error = (
                "设备登记正在进行，请等待完成后再操作"
                if self._runner.busy
                else "无法启动登记任务，请重试"
            )
            self._selection_error = self._registration_error
            self._refresh()
            return
        self._registration_task = replace(task, runner_generation=generation)
        # busy/状态通知必须在 submit 成功并绑定 generation 后发布，已挂载的 QML
        # 才能在同一轮转换里禁用登记、取消、角色与页面变异入口。
        self._refresh()

    def _simulated_registration_result(self, device, role, endpoint):
        existing_labels = (
            getattr(current, "label", None)
            for current in self._devices.values()
            if current is not device
        )
        label = generate_instrument_label(device.identity.full_code, existing_labels)
        instrument = Instrument(
            id=0,
            vendor=device.identity.vendor,
            model=device.identity.model,
            full_code=device.identity.full_code,
            device_key=device.identity.device_key,
            order_no=device.identity.order_no,
            firmware=device.identity.firmware,
            status=DeviceStatus.UNKNOWN,
            role=role,
            endpoints=(endpoint,),
            label=label,
        )
        preview = self.device_registration.preview(
            identity=device.identity, raw_idn=device.idn, role=role
        )
        return DeviceRegistrationResult(
            instrument,
            preview.model_support_status,
            preview.model_support_reason,
        )

    def _task_is_current(self, task):
        if task is None or task is not self._registration_task:
            return False
        if task.runner_generation != getattr(self._runner, "_generation", None):
            return False
        if self._closed or self.wizard.page != "discovery":
            return False
        if self._flow.phase is not DiscoveryPhase.INTERACTIVE:
            return False
        if self._generation != task.session_generation:
            return False
        device = self._devices.get(task.key)
        if device is None:
            return False
        if device.identity != task.identity:
            return False
        if device.idn != task.raw_idn or task.request.raw_idn != task.raw_idn:
            return False
        if device.ip != task.ip or device.port != task.port:
            return False
        expected_source = SCAN_MODE_SIMULATED if self._simulated else SCAN_MODE_NETWORK
        if task.source != expected_source or task.request.scan_source != expected_source:
            return False
        if task.role not in DEVICE_ROLES:
            return False
        if getattr(device, "registered", False):
            return False
        if self.wizard.write_block_reason():
            return False
        return True

    def _registration_succeeded(self, result):
        task = self._registration_task
        if not self._task_is_current(task):
            return
        instrument = getattr(result, "instrument", None)
        device = self._devices.get(task.key)
        if instrument is None or device is None:
            self._registration_failed(ValueError("登记结果无效"))
            return
        label = str(getattr(instrument, "label", "") or "")
        if str(getattr(instrument, "device_key", "") or "") != task.identity.device_key:
            self._registration_failed(ValueError("登记结果与目标设备不一致"))
            return
        self._devices[task.key] = _with_registration_facts(device, task.role, label)
        self._model_support[task.key] = _dto_support_fields(
            getattr(result, "model_support_status", ""),
            getattr(result, "model_support_reason", ""),
        )
        self._register_key = ""
        self._register_role = ""
        self._registration_error = ""
        self._selection_error = ""
        self._refresh()

    def _registration_failed(self, error):
        task = self._registration_task
        if not self._task_is_current(task):
            return
        message = str(error) or type(error).__name__
        failure = f"登记 {task.display_name} 失败：{message}"
        self._registration_error = failure
        self._selection_error = failure
        self._refresh()

    def _registration_finished(self):
        self._registration_task = None
        self._registration_capture = None
        self._refresh()

    def _cancel_scan(self):
        """取消本次查找：丢弃挂起结论并回到 IDLE，迟到扫描信号按代次作废。

        与 Widgets 的 ``cancel_scan`` 同一条路径：流程还允许取消时，清空本次结果
        （代次递增、协作停止线程、流程 ``reset``）再写取消说明；等待牌堆已经收拢、
        结果还没落位时也在这里一并丢弃，不会随后又发牌。
        """
        if not self._flow.can_cancel:
            return
        self._clear_state()
        self._set_outcome("扫描已取消")

    def cancel_scan(self):
        self._cancel_scan()

    def _start_scan(self):
        if self._closed or self._runner.busy:
            return
        self._clear_state()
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
        self._model_support.clear()
        self._register_key = ""
        self._register_role = ""
        self._registration_error = ""
        for device in order_devices_for_cards(result.devices):
            identity = device.identity.device_key if device.identity is not None else ""
            key = f"{self._generation}:{identity}:{device.ip}:{device.port}"
            self._devices[key] = device
            if (
                getattr(device, "registered", False)
                and device.role in DEVICE_ROLES
                and self.device_registration is not None
            ):
                try:
                    preview = self.device_registration.preview(
                        identity=device.identity,
                        raw_idn=device.idn,
                        role=device.role,
                    )
                except (TypeError, ValueError):
                    preview = None
                if preview is not None:
                    self._model_support[key] = _dto_support_fields(
                        getattr(preview, "model_support_status", ""),
                        getattr(preview, "model_support_reason", ""),
                    )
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
            support_status, support_reason, support_text = self._model_support.get(
                key, ("", "", "")
            )
            rows.append((
                key, code, " · ".join(filter(None, (model, role_label(device.role)))),
                device.ip, card_status_text(device), card_tooltip(device, detail),
                QUrl.fromLocalFile(str(picture)) if picture else QUrl(),
                device_applicable(device), key in self._selected,
                device_registrable(device, simulated=self._simulated),
                support_status, support_reason, support_text,
            ))
        self.replace_rows(rows)
        self.registrationChanged.emit()
