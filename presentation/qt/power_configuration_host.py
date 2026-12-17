"""混合窗口的电源配置宿主：以 QML 共享视图承接电源编辑会话。

旧 Widgets 电源配置页已在 PG-05 H9b 退役。本宿主把 ``PowerConfigurationHost.qml``
（共享 ``PowerConfigurationForm`` + ``WizardCardTransition``）挂进混合 ``MainWindow``，
把配置编辑、设备重绑、计划回填、只读与卡片展开交给共享 ``PowerEditSession`` /
``PowerFormState`` / ``ConfigurationFormAdapter``；宿主自身只保留原页面公开的窄信号、
页面生命周期与卡片展开接口。
"""

from __future__ import annotations

from typing import Any, Mapping

from PySide6.QtCore import QMetaObject, QObject, QRect, Qt, Slot, Signal
from PySide6.QtWidgets import QVBoxLayout, QWidget

from .config_form_bindings import bound_power_supply_entries, power_supply_bindings
from .config_projection import ConfigBackfillError, default_power_config
from .power_card_model import CHANNEL_NAMES
from .quick.power_edit_session import PowerEditSession

__all__ = ["PowerConfigurationHost"]


class _HostWizard(QObject):
    """把共享编辑会话的向导调用收敛到宿主信号与只读门禁。"""

    def __init__(self, host: "PowerConfigurationHost") -> None:
        super().__init__(host)
        self._host = host
        self.page = "power"

    def run_edit_block_reason(self):
        return None

    def write_block_reason(self):
        return self._host._write_block_reason()

    def show_page(self, page):
        if self._host._finalizing():
            return
        if page == "rack":
            self._host._request_back()
        elif page == "test":
            self._host._request_next()

    def returnToWelcome(self):
        if not self._host._finalizing():
            self._host._request_back()


class _PowerHostBinding(PowerEditSession):
    """宿主使用的共享电源会话绑定，只补宿主专用的信号与过渡门禁。"""

    def __init__(self, wizard, host: "PowerConfigurationHost") -> None:
        self._host = host
        super().__init__(wizard)

    def _extra_edit_block(self):
        return self._host._write_block_reason()

    @Slot()
    def morphFinished(self) -> None:
        self._host._on_morph_finished()

    @Slot(str, str, str, bool)
    def toggle(self, supply, channel, kind, enabled):
        if kind != "calibration":
            super().toggle(supply, channel, kind, enabled)
            return
        route = (supply, channel)
        before = route in {
            (item["supply_id"], item["channel"])
            for item in self.read_drain_channels()
        }
        super().toggle(supply, channel, kind, enabled)
        after = route in {
            (item["supply_id"], item["channel"])
            for item in self.read_drain_channels()
        }
        if before != after:
            self._host.efficiency_calibration_changed.emit(
                supply, channel, bool(after)
            )


class PowerConfigurationHost(QWidget):
    """电源配置步骤的 QML 宿主，保留原页面公开的窄信号与摆位接口。"""

    validation_failed = Signal(str)
    driver_mode_changed = Signal(bool)
    efficiency_calibration_changed = Signal(str, str, bool)
    fragment_changed = Signal()
    input_changed = Signal()
    form_projected = Signal()
    configuration_loaded = Signal()
    back_requested = Signal()
    next_requested = Signal()

    def __init__(self, config: Any = None, parent: Any = None) -> None:
        super().__init__(parent)
        self.setObjectName("powerConfigurationHost")
        self._controller: Any | None = None
        self._read_only_reason: str | None = None
        self._entry_reset_pending = True
        self._morph_running = False
        self._skip_intro_fade = False
        self._intro_visible = True
        self._morph_token = 0
        self._wizard = _HostWizard(self)
        self._session = _PowerHostBinding(self._wizard, self)
        self._session._host_input_changed = self.input_changed.emit
        self._session.fragment_changed.connect(self.fragment_changed.emit)
        self._session.validation_failed.connect(self.validation_failed.emit)

        from .quick.host import QuickHost

        self._quick_host = QuickHost(self)
        self._quick_host.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._quick_view = self._quick_host
        self._quick_host.load_component(
            "PowerConfigurationHost.qml", {"form": self._session}
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._quick_host, 1)
        self._session.apply_config(config if isinstance(config, dict) else {})
        self._session.mark_clean()
        self._entry_reset_pending = True

    # ---- 页面协议 -----------------------------------------------------------

    @property
    def controller(self):
        return self._controller

    def bind_controller(self, controller: Any) -> None:
        if controller is None:
            raise TypeError("controller 不能为 None")
        self._controller = controller

    @property
    def session(self):
        return self._session

    @property
    def binding(self):
        return self._session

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
    def test_mode_enabled(self) -> bool:
        return bool(self._session.test_mode_enabled)

    @test_mode_enabled.setter
    def test_mode_enabled(self, value: Any) -> None:
        self._session.test_mode_enabled = bool(value)

    @property
    def read_only_reason(self) -> str | None:
        return self._read_only_reason

    @read_only_reason.setter
    def read_only_reason(self, value: str | None) -> None:
        self.set_read_only(value)

    @property
    def form_adapter(self):
        return self._session._adapter()

    @property
    def power_config_widgets(self):
        return self._session.power_config_widgets

    @property
    def dut_power_plan_editor(self):
        return self._session.dut_power_plan_editor

    @property
    def driver_power_plan_editor(self):
        return self._session.driver_power_plan_editor

    @property
    def state(self):
        return self._session.state

    @property
    def devices(self):
        return self._session.devices

    @property
    def supplies(self):
        return self._session.supplies

    def _finalizing(self) -> bool:
        return bool(getattr(self._session, "_finalizing", False))

    def _write_block_reason(self):
        if self._morph_running:
            return "正在播放卡片展开动画。"
        return None

    def _request_back(self) -> None:
        if self._finalizing() or self._morph_running:
            return
        self.back_requested.emit()

    def _request_next(self) -> None:
        if self._finalizing() or self._morph_running:
            return
        self.next_requested.emit()

    def request(self, action: str) -> None:
        self._session.request(action)

    # ---- 进入与页面生命周期 -----------------------------------------------

    def enter(self) -> None:
        """首次进入按当前会话模式回到电源初始值；往返不丢本次编辑。"""
        if self._entry_reset_pending:
            self._entry_reset_pending = False
            if self._read_only_reason is None:
                self.reset_to_defaults()

    def reset_to_defaults(self) -> None:
        self.apply_config(
            default_power_config(self.config, self.device_bindings)
        )

    def set_test_mode(self, enabled: bool) -> None:
        enabled = bool(enabled)
        self._session.set_test_mode(enabled)
        self._entry_reset_pending = True
        self.driver_mode_changed.emit(enabled)

    def apply_device_bindings(self, bindings: Any) -> None:
        self._session.apply_device_bindings(bindings)
        self.form_projected.emit()
        self.fragment_changed.emit()

    def set_read_only(self, reason: str | None) -> None:
        reason = (reason or "").strip() or None
        self._read_only_reason = reason
        self._session.set_read_only(reason)
        self.form_projected.emit()

    def set_finalizing(self, active: bool) -> None:
        was = self._finalizing()
        active = bool(active)
        if active == was:
            return
        self._session.set_finalizing(active)

    # ---- 卡片视图与展开过渡 -----------------------------------------------

    def rack_slots(self) -> dict[str, int]:
        return self._session.rack_slots()

    def set_rack_slots(self, slots: Any) -> None:
        cleaned: dict[str, int] = {}
        if isinstance(slots, Mapping):
            for supply_id, index in slots.items():
                try:
                    value = int(index)
                except (TypeError, ValueError):
                    continue
                if 0 <= value < 9:
                    cleaned[str(supply_id)] = value
        self._session.set_rack_slots(cleaned)
        self.form_projected.emit()

    def play_card_morph(self, start_rects: Any) -> bool:
        """从排布页卡片位置展开到卡片墙；返回是否真的播放了过渡。"""
        if self._morph_running:
            self.finish_card_morph()
        if not isinstance(start_rects, Mapping) or not start_rects:
            self._set_intro_visible(True)
            return False
        starts = {
            str(key): rect
            for key, rect in start_rects.items()
            if isinstance(rect, QRect) and not rect.isEmpty()
        }
        if not starts:
            self._set_intro_visible(True)
            return False
        supplies = list(self._session.supplies) or list(self.power_config_widgets)
        if not supplies:
            self._set_intro_visible(True)
            return False
        mapped: dict[str, dict[str, float]] = {}
        for supply_id in supplies:
            source = self._session._sources.get(supply_id, {})
            names = {str(supply_id)}
            for field in ("label", "full_code"):
                value = source.get(field) if isinstance(source, Mapping) else None
                if isinstance(value, str) and value.strip():
                    names.add(value.strip())
            rect = starts.get(supply_id)
            if rect is None:
                rect = next((starts[name] for name in names if name in starts), None)
            if rect is None:
                continue
            top_left = self.mapFromGlobal(rect.topLeft())
            mapped[str(supply_id)] = {
                "x": float(top_left.x()),
                "y": float(top_left.y()),
                "width": float(rect.width()),
                "height": float(rect.height()),
            }
        root = self._quick_host.rootObject()
        if not mapped or root is None:
            self._set_intro_visible(True)
            return False
        self._morph_token += 1
        self._morph_running = True
        self._skip_intro_fade = False
        self._intro_visible = False
        root.setProperty(
            "morphRequest",
            {"token": self._morph_token, "starts": mapped},
        )
        return True

    def finish_card_morph(self) -> None:
        if self._morph_running:
            self._skip_intro_fade = True
            root = self._quick_host.rootObject()
            if root is not None:
                QMetaObject.invokeMethod(root, "finishMorphNow")
            if self._morph_running:
                self._morph_running = False
                self._skip_intro_fade = False
                self._set_intro_visible(True)
            return
        self._set_intro_visible(True)

    def _set_intro_visible(self, visible: bool) -> None:
        self._intro_visible = bool(visible)
        if not visible:
            return
        root = self._quick_host.rootObject()
        if root is not None:
            QMetaObject.invokeMethod(root, "settleIntro")

    def _on_morph_finished(self) -> None:
        if not self._morph_running:
            return
        self._morph_running = False
        if self._skip_intro_fade:
            self._skip_intro_fade = False
            self._set_intro_visible(True)
        else:
            self._intro_visible = True

    def intro_visible(self) -> bool:
        return bool(self._intro_visible)

    def card_morph_running(self) -> bool:
        return bool(self._morph_running)

    # ---- 配置读写 -----------------------------------------------------------

    def apply_config(self, config: Any) -> None:
        if not isinstance(config, dict):
            raise ConfigBackfillError(
                "冻结配置必须是 JSON 对象（dict），无法确定性地回填电源配置"
            )
        previous_bindings = self._session.device_bindings
        previous_mode = self._session.test_mode_enabled
        try:
            self._session.apply_config(config)
        except ConfigBackfillError:
            self._session.device_bindings = previous_bindings
            self._session.test_mode_enabled = previous_mode
            self._session._build_channels(self._session.config, keep_fields=True)
            raise
        self._entry_reset_pending = False
        self.configuration_loaded.emit()
        self.form_projected.emit()

    def build_fragment(self, base: Any = None) -> dict[str, Any]:
        return self._session._adapter().read_power_fragment(base)

    def build_config(self, base: Any = None) -> dict[str, Any]:
        return self._session.build_config(base)

    def validate(self) -> bool:
        return self._session.validate()

    def input_errors(self) -> dict[str, str]:
        return self._session.input_errors()

    def capture_edit_state(self):
        return (
            self._session.capture_edit_state(),
            self._entry_reset_pending,
            dict(self.rack_slots()),
        )

    def restore_edit_state(self, state) -> None:
        session_state, pending, slots = state
        self._session.restore_edit_state(session_state)
        self._entry_reset_pending = pending
        self._session.set_rack_slots(slots)
        self.form_projected.emit()

    def mark_clean(self) -> None:
        self._session.mark_clean()

    def is_dirty(self) -> bool:
        return self._session.is_dirty() or bool(self._session.input_errors())

    # ---- 计划、漏极与候选 ---------------------------------------------------

    def read_drain_channels(self) -> list[dict[str, str]]:
        return self._session.read_drain_channels()

    def read_efficiency_calibration_channels(self) -> tuple[tuple[str, str], ...]:
        return tuple(
            (item["supply_id"], item["channel"])
            for item in self.read_drain_channels()
        )

    def get_enabled_power_supplies(self) -> list[str]:
        return list(bound_power_supply_entries(self.device_bindings))

    def reset_power_plans(self) -> None:
        self._session.reset_power_plans()
        self._session.changed.emit()

    def apply_power_plan_config(
        self, config: Any, *, driver_plan_active: bool | None = None
    ) -> None:
        self._session.apply_power_plan_config(
            config, driver_plan_active=driver_plan_active
        )
        self._session.changed.emit()

    def update_power_supply_options(self) -> None:
        self._session._build_channels(self._session.config, keep_fields=True)
        self._session.changed.emit()
        self.fragment_changed.emit()
