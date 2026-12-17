"""QML 仪表配置步骤的宿主：扫描面板与配置会话的窄接口装配。

H8a 退役旧 Widgets 仪器配置页面后，整屏发现步骤由本宿主承载：``DeviceDiscovery.qml``
负责呈现与交互，``InstrumentDiscoveryPanel`` 继续作为发现流程、扫描线程与结果卡片的
事实来源，配置写入仍经 :class:`application.ports.device_binding.DeviceBindingPort`
提交给现有配置会话。本模块不持有配置页实例、不写文件、不解析配置文档，也不自己连仪器。
"""

from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QVBoxLayout, QWidget

from application.configuration_view_model import ConfigurationViewState
from application.device_binding import ApplyDeviceSelectionRequest
from application.ports.device_binding import DeviceBindingPort
from application.ports.device_discovery import DEMO_SUBNET

from .config_form_bindings import binding_address, binding_records
from .instrument_discovery_panel import (
    BOX_STATE_RESULTS,
    InstrumentDiscoveryPanel,
    subnet_from_address,
)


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

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # 面板继续拥有扫描流程、卡片与状态行；QML 是唯一的可见界面，因此面板本身
        # 不进入版面，只作为 QML 绑定的事件与数据来源。
        self.discovery_panel = InstrumentDiscoveryPanel(
            scanner_factory=self._scanner_factory,
            default_subnet=self._default_scan_subnet(self.binding_port.view_state()),
            parent=self,
        )
        self.discovery_panel.quick_view = True
        self.discovery_panel.setVisible(False)
        self.discovery_panel.setGeometry(self.rect())

        from .quick.configuration_form import mount_form
        from .quick.discovery import DiscoveryBinding

        host, self._quick_view = mount_form(
            self, "DeviceDiscovery.qml", DiscoveryBinding
        )
        self._quick_host = host
        layout.addWidget(host, 1)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        panel = getattr(self, "discovery_panel", None)
        if panel is not None:
            panel.setGeometry(self.rect())

    # ---- 选择与写入 -------------------------------------------------------

    def request_select_all(self) -> None:
        """选中本次扫描结果里所有可应用的设备。"""
        self.discovery_panel.select_all_devices()

    def request_next(self) -> None:
        """写入本次勾选的设备，然后请求进入“仪器排布”页。

        这里的检查是最后一道边界，不依赖按钮是否可见：未完成本次查找、没有可应用
        设备、没有勾选、选择有歧义或绑定端口拒绝时都留在本步，不发出推进信号。
        """
        panel = self.discovery_panel
        if not panel.is_interactive():
            panel.show_message("请先查找设备，并在本次结果中选择要使用的设备")
            return
        if not panel.has_selectable_devices():
            panel.show_message(
                "本次查找没有可应用的设备；请检查设备表登记或调整扫描范围后重试"
            )
            return
        assignments, problems = panel.selected_assignments()
        if problems:
            panel.show_message("；".join(problems))
            return
        if not assignments:
            panel.show_message(
                "请先勾选本次测试所需的设备（测试角色来自设备表登记，不需要选择）"
            )
            return
        request = ApplyDeviceSelectionRequest.from_assignments(assignments)
        if not self.binding_port.apply_selection(request).ok:
            return
        panel.restore_scan_result_status()
        self.next_requested.emit()

    # ---- 进入步骤 ---------------------------------------------------------

    def enter(self) -> None:
        """每次从欢迎页进入时按当前配置重置发现面板。"""
        state = self.binding_port.view_state()
        panel = self.discovery_panel
        panel.clear_results()
        panel.subnet_edit.setText(self._default_scan_subnet(state) or DEMO_SUBNET)
        if state.legacy_binding_count:
            self.log_message.emit(
                f"有 {state.legacy_binding_count} 台设备的连接沿用已保存的配置，未扫描确认"
            )

    def resume(self) -> None:
        """从仪器排布页返回：保留本次结果与勾选，没有结果时才回到干净起点。"""
        panel = self.discovery_panel
        if panel.box_state() != BOX_STATE_RESULTS:
            self.enter()

    # ---- 扫描框初值 -------------------------------------------------------

    def _default_scan_subnet(self, state: ConfigurationViewState) -> str | None:
        """扫描框初值：优先已绑定设备的地址，其次配置里已有的仪器地址。"""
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
        """扫描线程无法停止时拒绝关闭，并保留面板所有权。"""
        panel = getattr(self, "discovery_panel", None)
        if panel is not None and not panel.shutdown():
            self.log_message.emit("设备扫描线程未能在关闭期限内停止")
            event.ignore()
            return
        super().closeEvent(event)


__all__ = ["DiscoveryHost"]
