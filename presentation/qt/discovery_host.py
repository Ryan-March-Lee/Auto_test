"""QML 仪表配置步骤的宿主：发现会话与配置写入的窄接口装配。

``DeviceDiscovery.qml`` 只消费 :class:`presentation.qt.quick.discovery_session.DiscoverySession`
的流程快照与列表投影；扫描线程、代次过滤和关闭协议由共享发现会话负责。配置写入仍经
:class:`application.ports.device_binding.DeviceBindingPort` 提交给现有配置会话。
"""

from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import QObject, QPoint, QSize, Signal
from PySide6.QtQuick import QQuickItem
from PySide6.QtWidgets import QVBoxLayout, QWidget

from application.configuration_view_model import ConfigurationViewState
from application.device_binding import ApplyDeviceSelectionRequest
from application.ports.device_binding import DeviceBindingPort

from .config_form_bindings import binding_address, binding_records
from .discovery_model import (
    card_model,
    card_status_text,
    device_applicable,
    role_label,
    subnet_from_address,
)
from .instrument_card_model import (
    CARD_HEIGHT,
    CARD_WIDTH,
    InstrumentCardData,
    device_code,
    instrument_picture_path,
)


class _DiscoveryCardSnapshot:
    """给旧排布页动画入口使用的只读卡片快照，不创建或持有 QWidget。"""

    def __init__(self, data: InstrumentCardData, item: QQuickItem | None) -> None:
        self.data = data
        self._item = item

    def width(self) -> int:
        return int(self._item.width()) if self._item is not None else CARD_WIDTH

    def height(self) -> int:
        return int(self._item.height()) if self._item is not None else CARD_HEIGHT

    def size(self) -> QSize:
        return QSize(self.width(), self.height())

    def devicePixelRatioF(self) -> float:
        if self._item is None or self._item.window() is None:
            return 1.0
        return float(self._item.window().effectiveDevicePixelRatio()) or 1.0

    def mapToGlobal(self, point: QPoint) -> QPoint:
        if self._item is None:
            return QPoint()
        from PySide6.QtCore import QPointF
        return self._item.mapToGlobal(QPointF(point)).toPoint()


class _DiscoveryStatusPort(QObject):
    """配置会话回写发现状态的窄端口，与宿主对外日志信号分开避免回环。"""

    log_message = Signal(str)

    def __init__(self, host: "DiscoveryHost") -> None:
        super().__init__(host)
        self._host = host

    def show_message(self, message: str) -> None:
        self._host.show_message(message)


class DiscoveryHost(QWidget):
    """整屏发现步骤的 QML 宿主，保留原页面公开的窄信号与提交通道。"""

    next_requested = Signal()
    return_welcome_requested = Signal()
    log_message = Signal(str)

    def __init__(
        self,
        binding_port: DeviceBindingPort,
        parent: Any = None,
        *,
        scanner_factory: Callable[[str], Any],
    ) -> None:
        super().__init__(parent)
        if not callable(scanner_factory):
            raise TypeError("仪表配置宿主必须显式注入扫描器工厂")
        self.setObjectName("discoveryPage")
        self.binding_port = binding_port
        self._scanner_factory = scanner_factory
        self._motion_enabled = False
        self.status_port = _DiscoveryStatusPort(self)

        from PySide6.QtCore import Qt
        from .quick.discovery_session import DiscoverySession
        from .quick.host import QuickHost

        self.discovery = DiscoverySession(self, scanner_factory)
        self.discovery.reset(self._default_scan_addresses(binding_port.view_state()))
        self._quick_host = QuickHost(self)
        self._quick_host.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._quick_view = self.discovery
        self._quick_host.load_component("DeviceDiscovery.qml", {"form": self.discovery})
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._quick_host, 1)

    # ---- DiscoverySession 需要的窄页面契约 --------------------------------

    @property
    def page(self) -> str:
        return "discovery" if self.isVisible() else ""

    @property
    def motionEnabled(self) -> bool:
        return self._motion_enabled

    def write_block_reason(self) -> str:
        return ""

    def apply_discovery(self, devices, *, simulated: bool) -> str:
        """校验并提交本次勾选结果；失败只返回原因，成功后才发出推进信号。"""
        discovery = self.discovery
        if discovery.phase().value != "interactive":
            message = "请先查找设备，并在本次结果中选择要使用的设备"
            discovery.show_message(message)
            return message
        if not discovery.discovery_state()["selectable"]:
            message = "本次查找没有可应用的设备；请检查设备表登记或调整扫描范围后重试"
            discovery.show_message(message)
            return message
        assignments, problems = discovery.selected_assignments()
        if problems:
            message = "；".join(problems)
            discovery.show_message(message)
            return message
        if not assignments:
            message = "请先勾选本次测试所需的设备（测试角色来自设备表登记，不需要选择）"
            discovery.show_message(message)
            return message
        mapping = [
            {
                "role": device.role,
                "label": device.label,
                "supply_id": device.supply_id,
                "address": device.visa_address,
                "vendor": device.identity.vendor,
                "model": device.identity.model,
                "full_code": device.identity.full_code,
                "device_key": device.identity.device_key,
                "ip": device.ip,
                "port": device.port,
                "known": device.is_known,
                "simulated": simulated,
            }
            for device in devices
        ]
        request = ApplyDeviceSelectionRequest.from_assignments(mapping)
        outcome = self.binding_port.apply_selection(request)
        if not outcome.ok:
            message = "；".join(issue.message for issue in outcome.issues)
            discovery.show_message(message)
            return message
        discovery.restore_scan_result_status()
        self.next_requested.emit()
        return ""

    def returnToWelcome(self) -> None:
        self.return_welcome_requested.emit()

    # ---- 选择与写入 -------------------------------------------------------

    def request_select_all(self) -> None:
        self.discovery.select_all_devices()

    def request_next(self) -> None:
        discovery = self.discovery
        if discovery.phase().value != "interactive":
            discovery.show_message("请先查找设备，并在本次结果中选择要使用的设备")
            return
        state = discovery.discovery_state()
        if not state["selectable"]:
            discovery.show_message(
                "本次查找没有可应用的设备；请检查设备表登记或调整扫描范围后重试"
            )
            return
        assignments, problems = discovery.selected_assignments()
        if problems:
            discovery.show_message("；".join(problems))
            return
        if not assignments:
            discovery.show_message(
                "请先勾选本次测试所需的设备（测试角色来自设备表登记，不需要选择）"
            )
            return
        devices = discovery.selected_devices()
        simulated = discovery.simulated
        error = self.apply_discovery(devices, simulated=simulated)
        if error:
            discovery.show_message(error)

    @staticmethod
    def _find_form_item(root, name: str):
        if root is None:
            return None
        stack = [root]
        while stack:
            item = stack.pop()
            if item.objectName() == name:
                return item
            stack.extend(item.childItems())
        return None

    def selected_card_snapshots(self) -> list[_DiscoveryCardSnapshot]:
        """返回选中卡片的只读快照，供旧排布页在切页前冻结动画起点。"""
        root = self._quick_host.rootObject()
        snapshots = []
        for key, device in self.discovery.selected_items():
            model = card_model(device)
            role = device.role or ""
            code, _detail = device_code(device)
            data = InstrumentCardData(
                heading=code,
                code=code,
                model=model,
                role=role_label(role),
                role_key=role,
                address=str(device.ip or ""),
                status=card_status_text(device),
                picture_path=instrument_picture_path(role, model),
                checkable=device_applicable(device),
                checked=True,
            )
            item = self._find_form_item(root, f"discovered_{key}")
            snapshots.append(_DiscoveryCardSnapshot(data, item))
        return snapshots

    # ---- 进入步骤 ---------------------------------------------------------

    def enter(self) -> None:
        state = self.binding_port.view_state()
        self.discovery.reset(self._default_scan_addresses(state))
        if state.legacy_binding_count:
            self.log_message.emit(
                f"有 {state.legacy_binding_count} 台设备的连接沿用已保存的配置，未扫描确认"
            )

    def resume(self) -> None:
        if not self.discovery.discovery_state()["hasResults"]:
            self.enter()

    def clear_results(self) -> None:
        self.discovery.clear()

    def cancel_scan(self) -> None:
        self.discovery.cancel_scan()

    def show_message(self, message: str) -> None:
        self.discovery.show_message(message)

    # ---- 扫描框初值 -------------------------------------------------------

    def _default_scan_addresses(self, state: ConfigurationViewState) -> list[str]:
        addresses = []
        for _key, record in binding_records(state.bindings):
            address = binding_address(record) or record.get("last_ip")
            if address:
                addresses.append(address)
        addresses.extend(state.instrument_addresses)
        return addresses

    @staticmethod
    def _default_scan_subnet(state: ConfigurationViewState) -> str | None:
        for _key, record in binding_records(state.bindings):
            subnet = subnet_from_address(binding_address(record) or record.get("last_ip"))
            if subnet:
                return subnet
        for address in state.instrument_addresses:
            subnet = subnet_from_address(address)
            if subnet:
                return subnet
        return None

    # ---- 生命周期 ---------------------------------------------------------

    def closeEvent(self, event) -> None:
        if not self.discovery.shutdown():
            self.log_message.emit("设备扫描线程未能在关闭期限内停止")
            event.ignore()
            return
        super().closeEvent(event)


__all__ = ["DiscoveryHost"]
