"""混合窗口的测试配置宿主：以 QML 共享表单承接测试参数编辑会话。

旧 Widgets 测试配置页已在 PG-05 H10 退役。本宿主把 ``TestConfigurationForm.qml``
挂进混合 ``MainWindow``，把测试参数、扫描计划、设备绑定与最终化状态交给共享
``TestEditSession`` / ``ConfigurationFormAdapter`` / ``ConfigurationViewModel``；
宿主自身只保留原页面公开的窄信号、页面生命周期、配置回填事务与运行门禁。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from typing import Any, Mapping

from PySide6.QtCore import QObject, Property, Signal, Slot, Qt
from PySide6.QtWidgets import QVBoxLayout, QWidget

from application.configuration_view_model import ConfigurationViewModel
from application.device_binding import ApplyDeviceSelectionRequest
from domain.instruments.labels import instrument_display_label

from .config_form_bindings import binding_records, effective_device_bindings, power_supply_binding_problems
from .config_projection import ConfigBackfillError
from .discovery_model import role_label
from .quick.test_edit_session import TestEditSession

__all__ = ["TestConfigurationHost"]

_DEFAULT_FINALIZE_TIP = (
    "校验并保存当前配置，释放旧端口并冻结执行上下文，然后检查全部仪器；"
    "连接成功后才进入测量，失败会留在本页"
)
_RECONNECT_FINALIZE_TIP = "使用当前执行上下文的冻结硬件快照重新连接仪器"


class _HostWizard(QObject):
    """把共享测试编辑会话的向导调用收敛到宿主。"""

    def __init__(self, host: "TestConfigurationHost") -> None:
        super().__init__(host)
        self._host = host
        self.page = "test"

    def run_edit_block_reason(self):
        return None

    def write_block_reason(self):
        return self._host.read_only_reason or self._host._simulation_reason()

    def can_return_to_measurement(self):
        return False

    def return_to_measurement(self):
        return None

    def show_page(self, _page):
        return None

    def report_message(self, _message):
        return None

    def open_snapshot_name(self):
        return None

    def finalize(self):
        self._host.request_finalize_run()

    def cancel(self):
        self._host.cancel_connection_requested.emit()


class _HostTestBinding(TestEditSession):
    """宿主使用的共享测试会话绑定，只补宿主窄信号与运行状态。"""

    validation_failed = Signal(str)

    def __init__(self, wizard, view_model, host: "TestConfigurationHost") -> None:
        self._host = host
        self._connection_cancelling = False
        self._cleanup_required = False
        self._connection_recovering = False
        self._reconnect_required = False
        super().__init__(wizard, view_model)

    def _editable(self):
        return not (
            self.read_only_reason
            or self._host._simulation_active
            or self._finalizing
        )

    def can_finalize(self):
        return bool(self._host.state["finalize"])

    def show_error(self, message):
        self._error = message or ""
        if self._error:
            self.validation_failed.emit(self._error)
        self.changed.emit()

    @Property("QVariantMap", notify=TestEditSession.changed)
    def state(self):
        read_only = self.read_only_reason or ""
        simulation = self._host._simulation_reason() or ""
        cleanup = bool(self._cleanup_required)
        recovering = bool(self._connection_recovering)
        cancelling = bool(self._connection_cancelling)
        finalizing = bool(self._finalizing)
        if self._reconnect_required:
            finalize_text = "重新连接仪器"
            finalize_tip = _RECONNECT_FINALIZE_TIP
        elif self._host._simulation_active:
            finalize_text = "进入仿真运行"
            finalize_tip = _DEFAULT_FINALIZE_TIP
        else:
            finalize_text = "连接仪器"
            finalize_tip = _DEFAULT_FINALIZE_TIP
        if cancelling:
            status = "正在取消连接…"
        elif finalizing:
            status = "正在连接仪器…"
        elif recovering:
            status = "正在恢复仪器连接并清理…"
        else:
            status = self.view_model.run_status
        return {
            "driver": self.test_mode_enabled,
            "readOnly": read_only,
            "simulation": simulation,
            "editable": self._editable(),
            "back": not finalizing and not recovering,
            "returnToMeasurement": False,
            "finalize": bool(self._host._finalize_entry_enabled)
            and not read_only
            and not finalizing
            and not cleanup,
            "cleanupRequired": cleanup,
            "recovering": recovering,
            "finalizeText": finalize_text,
            "finalizeTip": finalize_tip,
            "status": status,
            "connecting": finalizing or recovering,
            "cancelling": cancelling,
            "error": self._error,
            "compression": self.compression_combo.index,
            "attenuator": self.attenuator_combo.index,
        }

    @Slot(str)
    def request(self, action):
        host = self._host
        if action == "cancel" and self._finalizing and not self._connection_cancelling:
            host.cancel_connection_requested.emit()
            return
        if self._finalizing:
            return
        if action == "retryCleanup" and self._cleanup_required and not self._connection_recovering:
            host.retry_cleanup_requested.emit()
        elif action == "recoverConnection" and self._cleanup_required and not self._connection_recovering:
            host.recover_connection_requested.emit()
        elif action == "back":
            if not self._connection_recovering:
                host.power_step_requested.emit()
        elif action == "save":
            host.request_save()
        elif action == "finalize":
            host.request_finalize_run()


class TestConfigurationHost(QWidget):
    """测试配置步骤的 QML 宿主，保留原页面公开的窄信号与配置事务接口。"""

    save_requested = Signal()
    finalize_run_requested = Signal()
    cancel_connection_requested = Signal()
    retry_cleanup_requested = Signal()
    recover_connection_requested = Signal()
    power_step_requested = Signal()
    validation_failed = Signal(str)
    driver_mode_changed = Signal(bool)
    discovery_message = Signal(str)
    device_selection_finished = Signal(object, str)
    form_changed = Signal()
    form_projected = Signal()
    configuration_loaded = Signal()

    def __init__(
        self,
        config: Any = None,
        parent: Any = None,
        *,
        coordinator: Any | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("testConfigurationHost")
        self._controller: Any | None = None
        self._coordinator = coordinator
        self._closed = False
        self._simulation_active = False
        self._finalize_entry_enabled = True
        self.shared_editing = False
        self.view_model = ConfigurationViewModel()
        self._wizard = _HostWizard(self)
        self._session = _HostTestBinding(self._wizard, self.view_model, self)
        self._session.validation_failed.connect(self.validation_failed.emit)
        self._session.form_changed.connect(self.form_changed.emit)

        from .quick.host import QuickHost

        self._quick_host = QuickHost(self)
        self._quick_host.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._quick_view = self._quick_host
        self._quick_host.load_component(
            "TestConfigurationForm.qml", {"form": self._session}
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._quick_host, 1)

        initial = config if isinstance(config, dict) else {}
        self._binding_problems_list: list[str] = []
        self._dirty_baseline: dict[str, Any] = {}
        self.apply_config(initial)

    # ---- 页面协议 -----------------------------------------------------------

    @property
    def controller(self):
        return self._controller

    def build_ui(self):
        return self

    def bind_controller(self, controller: Any) -> None:
        if controller is None:
            raise TypeError("controller 不能为 None")
        self._controller = controller

    def on_activated(self) -> None:
        if self._closed:
            return
        self._session.changed.emit()

    def on_deactivated(self) -> None:
        return None

    def close(self) -> bool:
        if not self._closed:
            self._closed = True
            self._controller = None
        super().close()
        return True

    # ---- 共享会话与视图模型 -------------------------------------------------

    @property
    def session(self):
        return self._session

    @property
    def binding(self):
        return self._session

    @property
    def coordinator(self):
        return self._coordinator

    @property
    def config(self) -> dict[str, Any]:
        return self._session.config

    @config.setter
    def config(self, value: Any) -> None:
        self._session.config = value

    @property
    def device_bindings(self) -> dict[str, Any]:
        return self._session.device_bindings

    @device_bindings.setter
    def device_bindings(self, value: Any) -> None:
        self._session.device_bindings = value if isinstance(value, Mapping) else {}

    @property
    def binding_problems(self) -> list[str]:
        return self._binding_problems_list

    @binding_problems.setter
    def binding_problems(self, value: Any) -> None:
        self._binding_problems_list = [str(item) for item in (value or [])]

    @property
    def test_mode_enabled(self) -> bool:
        return bool(self._session.test_mode_enabled)

    @test_mode_enabled.setter
    def test_mode_enabled(self, value: Any) -> None:
        self._session.test_mode_enabled = bool(value)

    @property
    def read_only_reason(self) -> str | None:
        return self._session.read_only_reason

    @read_only_reason.setter
    def read_only_reason(self, value: str | None) -> None:
        self.set_read_only(value)

    @property
    def form_adapter(self):
        return self._session.form_adapter()

    @property
    def state(self):
        return self._session.state

    @property
    def frequency_import_error(self) -> str | None:
        return self._session.frequency_import_error

    @property
    def power_scan_import_error(self) -> str | None:
        return self._session.power_scan_import_error

    @property
    def power_scan_plan_rows(self):
        return self._session.power_scan_plan_rows

    def _simulation_reason(self) -> str | None:
        if not self._simulation_active:
            return None
        return self._session.simulation_reason or None

    def _finalizing(self) -> bool:
        return bool(getattr(self._session, "_finalizing", False))

    @staticmethod
    def _binding_problems_of(config: Any) -> list[str]:
        devices = config.get("device_bindings") if isinstance(config, dict) else None
        return [
            f"设备绑定不可用：{problem}"
            for problem in power_supply_binding_problems(devices)
        ]

    def view_state(self):
        return self.view_model.view_state()

    # ---- 状态与门禁 ---------------------------------------------------------

    def set_test_mode(self, enabled: bool) -> None:
        enabled = bool(enabled)
        self._session.set_test_mode(enabled)
        self._dirty_baseline = deepcopy(self.build_config(self.config))
        self._session.mark_clean()
        if not self.shared_editing:
            self.view_model.mark_clean()
        self.driver_mode_changed.emit(enabled)
        self.form_projected.emit()

    def set_read_only(self, reason: str | None) -> None:
        reason = (reason or "").strip() or None
        self._session.set_read_only(reason)
        self.form_projected.emit()

    def set_simulation_mode(self, active: bool, reason: str | None = None) -> None:
        active = bool(active)
        reason = (reason or "").strip() or None
        self._simulation_active = active
        self._session.simulation_reason = reason if active else None
        self._session.changed.emit()
        self.form_projected.emit()

    def set_finalizing(self, active: bool) -> None:
        active = bool(active)
        if active == self._finalizing():
            return
        self._session._connection_cancelling = False
        self._session.set_finalizing(active)
        self.form_projected.emit()

    def set_connection_cancelling(self) -> None:
        self._session._connection_cancelling = True
        self._session.changed.emit()
        self.form_projected.emit()

    def set_cleanup_required(self, active: bool) -> None:
        self._session._cleanup_required = bool(active)
        self._session.changed.emit()
        self.form_projected.emit()

    def set_connection_recovering(self, active: bool) -> None:
        self._session._connection_recovering = bool(active)
        self._session.changed.emit()
        self.form_projected.emit()

    def set_reconnect_required(self, required: bool) -> None:
        self._session._reconnect_required = bool(required)
        self._session.changed.emit()
        self.form_projected.emit()

    def set_finalize_entry_enabled(self, enabled: bool) -> None:
        self._finalize_entry_enabled = bool(enabled)
        self._session.changed.emit()
        self.form_projected.emit()

    def set_run_status(self, text: str) -> None:
        self.view_model.set_run_status(text)
        self._session.runStatusChanged.emit()
        self._session.changed.emit()
        self.form_projected.emit()

    def driver_mode_requested(self) -> bool:
        return bool(self._session.test_mode_enabled)

    def request_save(self) -> None:
        if (
            self._finalizing()
            or self.read_only_reason
            or self._simulation_active
        ):
            return
        if self.validate():
            self.save_requested.emit()

    def request(self, action: str) -> None:
        self._session.request(action)

    def request_finalize_run(self) -> None:
        if self._finalizing() or self.read_only_reason:
            return
        if self.validate():
            self.finalize_run_requested.emit()

    def show_power_validation_error(self, message: str) -> None:
        if self.isVisible():
            self._session.show_error(f"电源配置：{message}")

    # ---- 配置读写与事务 -----------------------------------------------------

    def apply_config(self, config: Any) -> None:
        if not isinstance(config, dict):
            raise ConfigBackfillError(
                "冻结配置必须是 JSON 对象（dict），无法确定性地回填测试配置"
            )
        previous = self.capture_edit_state()
        try:
            self._session.apply_config(config)
        except ConfigBackfillError:
            self.restore_edit_state(previous)
            raise
        self.binding_problems = self._binding_problems_of(config)
        built = self.build_config(self.config)
        self._dirty_baseline = deepcopy(built)
        if not self.shared_editing:
            self.view_model.load(built, bindings=self.device_bindings)
        self._session.mark_clean()
        if self.binding_problems:
            self.discovery_message.emit("；".join(self.binding_problems))
        self.configuration_loaded.emit()
        self.form_projected.emit()

    def read_configuration_form(self, base: Any = None):
        reading = self.form_adapter.read_form(base)
        config = reading.document
        if self.device_bindings:
            config["device_bindings"] = deepcopy(self.device_bindings)
        else:
            config.pop("device_bindings", None)
        return replace(reading, document=config)

    def build_config(self, base: Any = None) -> dict[str, Any]:
        reading = self.read_configuration_form(base)
        if not self.shared_editing:
            self.view_model.update_form(reading.document, bindings=self.device_bindings)
            self.view_model.update_test_parameters(reading.test_parameters)
        return reading.document

    def validate(self) -> bool:
        self.build_config()
        errors = [
            *self.binding_problems,
            *self._session.input_errors().values(),
            *self.form_adapter.validation_errors(),
        ]
        return self.form_adapter.report_errors(errors)

    def input_errors(self) -> dict[str, str]:
        return self._session.input_errors()

    def capture_edit_state(self):
        return (
            self._session.capture_edit_state(),
            list(self.binding_problems),
            deepcopy(self._dirty_baseline),
        )

    def restore_edit_state(self, state) -> None:
        session_state, problems, baseline = state
        self._session.restore_edit_state(session_state)
        self.binding_problems = problems
        self._dirty_baseline = deepcopy(baseline)
        self.form_projected.emit()

    def mark_clean(self) -> None:
        self._dirty_baseline = deepcopy(self.build_config(self.config))
        self._session.mark_clean()
        if not self.shared_editing:
            self.view_model.mark_clean()

    def is_dirty(self) -> bool:
        current = self.build_config(self.config)
        return (
            (not self.shared_editing and self.view_model.dirty)
            or current != self._dirty_baseline
            or bool(self.input_errors())
        )

    # ---- 设备绑定 -----------------------------------------------------------

    def apply_device_selection(self, request):
        if not isinstance(request, ApplyDeviceSelectionRequest):
            raise TypeError(
                "request 必须是 ApplyDeviceSelectionRequest，"
                f"收到 {type(request).__name__}"
            )
        outcome = self.view_model.apply_device_selection(request)
        result = outcome.result
        if not result.ok:
            message = "；".join(issue.message for issue in result.issues)
            self.validation_failed.emit(message)
            self.device_selection_finished.emit(result, message)
            return result

        previous = self._binding_labels(self.device_bindings)
        self._session.device_bindings = outcome.state.bindings_snapshot()
        self.binding_problems = []
        message = "已应用发现设备: " + "，".join(
            self._applied_labels(result.applied)
        )
        current = self._binding_labels(self.device_bindings)
        removed = [label for label in previous if label not in set(current)]
        if removed:
            message += "；已移除本次未勾选的旧绑定: " + "、".join(removed)
        if result.simulated:
            message += "（模拟数据，仅用于离线演示，不能用于真实测量）"
        self.discovery_message.emit(message)
        self.device_selection_finished.emit(result, message)
        self.form_projected.emit()
        return result

    @staticmethod
    def _applied_labels(applied) -> list[str]:
        labels: list[str] = []
        for item in applied:
            if item.supply_id:
                labels.append(f"电源 {item.supply_id}")
            else:
                name = item.model or item.full_code or item.ip
                labels.append(f"{role_label(item.role) or item.role} {name}")
        return labels

    @staticmethod
    def _binding_labels(bindings) -> list[str]:
        labels: list[str] = []
        for key, record in binding_records(bindings):
            if key in ("signal_generator", "spectrum_analyzer"):
                text = instrument_display_label(record.get("label"), record.get("model"))
                labels.append(f"{role_label(key) or key} {text}".strip())
            else:
                labels.append(f"电源 {key}")
        return labels
