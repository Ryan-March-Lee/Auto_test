"""Independent power editor sharing the plan state and configuration projection."""

from collections.abc import Mapping
from copy import deepcopy

from PySide6.QtCore import QObject, Property, Signal, Slot

from application.dto.amplifier_inputs import MAX_INTER_CHANNEL_DELAY_S
from domain.instruments.labels import supply_identity_text

from ..config_form_adapter import ConfigurationFormAdapter
from ..config_form_bindings import (
    bound_power_supply_entries,
    effective_device_bindings,
    power_supply_bindings,
)
from ..config_power_assignments import POWER_SUPPLY_CHANNELS
from ..config_projection import ConfigBackfillError, projected_driver_mode
from ..power_card_model import VALUE_LIMITS
from ..power_form_state import PowerFormState
from ..rack_layout import normalize_rack_slots
from .edit_fields import CheckField, NumberField

_NUMERIC = {**VALUE_LIMITS, "power_on_delay": (0.0, MAX_INTER_CHANNEL_DELAY_S)}
_GROUPS = {"dut": "dut_amplifier", "driver": "driver_amplifier"}


class PowerEditSession(QObject):
    changed = Signal()
    suppliesChanged = Signal()
    fragment_changed = Signal()
    validation_failed = Signal(str)

    def __init__(self, wizard):
        super().__init__(wizard)
        self.wizard = wizard
        self.plans = PowerFormState(sources={}, choices={}, parent=self)
        self.dut_power_plan_editor = self.plans.dut_power_plan_editor
        self.driver_power_plan_editor = self.plans.driver_power_plan_editor
        self._editors = {"dut": self.dut_power_plan_editor, "driver": self.driver_power_plan_editor}
        self.power_config_widgets = {}
        self._slots = {}
        self._supplies = []
        self._sources = {}
        self._choices = {}
        self.read_only_reason = None
        self._finalizing = False
        self._host_input_changed = None
        self.apply_config({})

    def _adapter(self):
        return ConfigurationFormAdapter(self, on_error=self._show_error)

    def _show_error(self, message):
        self._error = message
        self.validation_failed.emit(message)
        self.changed.emit()

    def _build_channels(self, config, *, keep_fields):
        instruments = config.get("instruments")
        supplies = instruments.get("power_supplies") if isinstance(instruments, Mapping) else None
        sources = dict(supplies) if isinstance(supplies, Mapping) else {}
        self._choices = bound_power_supply_entries(self.device_bindings)
        records = power_supply_bindings(self.device_bindings)
        for supply in self._choices:
            entry = dict(sources.get(supply) or {})
            record = records.get(supply, {})
            for field in ("label", "model", "full_code", "device_key"):
                value = record.get(field)
                if isinstance(value, str) and value.strip():
                    entry[field] = value
            entry.setdefault("label", supply)
            sources[supply] = entry
        sources = {key: value if isinstance(value, Mapping) else {} for key, value in sources.items()}
        self._sources = {str(key): dict(value) for key, value in sources.items()}
        self.plans.set_power_choices(sources, self._choices)
        previous = self.power_config_widgets if keep_fields else {}
        self.power_config_widgets = {
            supply: previous.get(supply) or {"channels": {
                channel: {**{key: NumberField(*limits) for key, limits in _NUMERIC.items()},
                          "voltage_protection_enabled": CheckField(),
                          "current_protection_enabled": CheckField()}
                for channel in POWER_SUPPLY_CHANNELS
            }} for supply in sources
        }
        if keep_fields:
            for supply in self.power_config_widgets.keys() - previous.keys():
                for channel in self.power_config_widgets[supply]["channels"].values():
                    channel["power_on_delay"].setValue(self._default_delay())

    @staticmethod
    def _default_delay():
        from ..config_projection import DEFAULT_POWER_ON_DELAY_S
        return DEFAULT_POWER_ON_DELAY_S

    def apply_config(self, config):
        if not isinstance(config, dict):
            raise ConfigBackfillError("电源配置必须是 JSON 对象")
        self.device_bindings = effective_device_bindings(config)
        self.test_mode_enabled = projected_driver_mode(config)
        self._build_channels(config, keep_fields=False)
        self.config = self._adapter().apply_power_configuration(config, driver_plan_active=self.test_mode_enabled)
        self._error = ""
        self.mark_clean()
        self.set_rack_slots(self._slots)

    def reset_power_plans(self):
        self.plans.reset_power_plans()

    def apply_power_plan_config(self, config, *, driver_plan_active=None):
        self.plans.apply_power_plan_config(config, driver_plan_active=driver_plan_active)

    def apply_device_bindings(self, bindings):
        self.device_bindings = bindings if isinstance(bindings, Mapping) else {}
        # 绑定整批替换是电源集合的权威来源：丢失绑定的电源离开卡片/表单，计划与漏极
        # 引用保留给正式校验报告（旧 Widgets 电源页的既定语义）。
        instruments = self.config.get("instruments") if isinstance(self.config, dict) else None
        if isinstance(instruments, dict):
            records = power_supply_bindings(self.device_bindings)
            supplies = instruments.get("power_supplies")
            if isinstance(supplies, dict):
                instruments["power_supplies"] = {
                    supply_id: entry
                    for supply_id, entry in supplies.items()
                    if supply_id in records
                }
        self._build_channels(self.config, keep_fields=True)
        self.set_rack_slots(self._slots)
        self._sync_drains_to_dut_calibration()

    def _calibration_routes(self, selected):
        supplies = list(self._supplies)
        supplies.extend(supply for supply in self.power_config_widgets if supply not in supplies)
        ordered = []
        for supply in supplies:
            for channel in POWER_SUPPLY_CHANNELS:
                route = (supply, channel)
                if route in selected and route not in ordered and self._mode(route) == "dut":
                    ordered.append(route)
        return [{"supply_id": supply, "channel": channel} for supply, channel in ordered]

    def _sync_drains_to_dut_calibration(self):
        selected = {
            (item["supply_id"], item["channel"])
            for item in self.read_drain_channels()
        }
        routes = self._calibration_routes(selected)
        if routes:
            self.plans.select_drain_routes(routes)

    def set_rack_slots(self, slots):
        self._slots = dict(slots)
        layout = normalize_rack_slots(slots, self.power_config_widgets)
        supplies = sorted(layout, key=layout.get)
        # Still show imported or unbound supplies even if the physical rack is full.
        supplies.extend(supply for supply in self.power_config_widgets if supply not in layout)
        if self._supplies != supplies:
            self._supplies = supplies
            self.suppliesChanged.emit()
        self.changed.emit()

    def rack_slots(self):
        return dict(self._slots)

    def set_test_mode(self, enabled):
        self.test_mode_enabled = bool(enabled)
        self.plans.set_driver_plan_active(enabled)
        self.changed.emit()

    def set_read_only(self, reason):
        self.read_only_reason = reason
        self.changed.emit()

    def set_finalizing(self, active):
        self._finalizing = active
        self.changed.emit()

    def read_drain_channels(self):
        return self.plans.read_drain_channels()

    def build_config(self, base=None):
        return self._adapter().build_power_configuration(base)

    def validate(self):
        return self._adapter().report_errors([*self.input_errors().values(), *self._adapter().power_validation_errors()])

    def _plan_snapshot(self):
        return {group: {"power_plan": self._editors[role].read_plan()} for role, group in _GROUPS.items()}

    def capture_edit_state(self):
        return deepcopy((self.config, self.device_bindings, self.power_config_widgets, self._plan_snapshot(),
                         self.read_drain_channels(), self.test_mode_enabled, self._clean, self._error, self._slots))

    def restore_edit_state(self, state):
        (self.config, self.device_bindings, fields, plans, drains, self.test_mode_enabled,
         self._clean, self._error, slots) = state
        self._build_channels(self.config, keep_fields=False)
        self.power_config_widgets = fields
        self.apply_power_plan_config({"power_supply_assignment": plans, "dut_config": {"drain_channel": drains}},
                                     driver_plan_active=self.test_mode_enabled)
        self.set_rack_slots(slots)

    def _signature(self):
        texts = {supply: {name: [field[key].text() for key in _NUMERIC] for name, field in item["channels"].items()}
                 for supply, item in self.power_config_widgets.items()}
        return self.build_config(), texts, self._plan_snapshot()

    def mark_clean(self):
        self._clean = self._signature()

    def is_dirty(self):
        return self._clean != self._signature()

    def input_errors(self):
        labels = {"voltage": "电压", "current": "电流", "power_on_delay": "上电间隔"}
        return {
            f"instruments.power_supplies.{supply}.{channel}.{key}": (
                f"{supply} {channel} {labels[key]}需要输入范围内的数值，最多 {fields[key].decimals} 位小数"
            )
            for supply, item in self.power_config_widgets.items()
            for channel, fields in item["channels"].items() if self._mode((supply, channel)) != "off"
            for key in _NUMERIC if fields[key].number() is None
        }

    def _mode(self, route):
        for role, editor in self._editors.items():
            if editor.is_active and route in editor.checked_routes():
                return role
        return "off"

    @Property("QStringList", notify=suppliesChanged)
    def supplies(self):
        return self._supplies

    @Property("QVariantMap", notify=changed)
    def state(self):
        reason = self.read_only_reason or self.wizard.run_edit_block_reason()
        blocked = reason or self._finalizing or self._extra_edit_block()
        return {"driver": self.test_mode_enabled, "editable": not blocked,
                "readOnly": reason or "", "back": True, "navigable": not self._finalizing,
                "backText": "返回欢迎页" if self.wizard.run_edit_block_reason() else "上一步",
                "error": self._error}

    def _extra_edit_block(self):
        return None

    @Property("QVariantMap", notify=changed)
    def devices(self):
        drains = {(item["supply_id"], item["channel"]) for item in self.read_drain_channels()}
        slots = normalize_rack_slots(self._slots, self.power_config_widgets)
        records = {}
        for supply, item in self.power_config_widgets.items():
            binding = self._choices.get(supply, {})
            source = self._sources.get(supply, {})
            channels = {}
            for channel, fields in item["channels"].items():
                route = (supply, channel)
                mode = self._mode(route)
                order = self._editors[mode].checked_routes() if mode != "off" else ()
                channels[channel] = {
                    "mode": mode, "enabled": mode != "off", "calibration": route in drains,
                    "voltageProtection": fields["voltage_protection_enabled"].isChecked(),
                    "currentProtection": fields["current_protection_enabled"].isChecked(),
                    "order": order.index(route) if order else -1,
                    "orders": [str(i) for i in range(1, len(order) + 1)],
                    **{key: fields[key].text() for key in _NUMERIC},
                    **{key + "Invalid": mode != "off" and fields[key].number() is None for key in _NUMERIC},
                }
            label = source.get("label") or binding.get("label")
            label = label.strip() if isinstance(label, str) and label.strip() else supply
            model = source.get("model") or binding.get("model") or ""
            records[supply] = {"label": label, "model": model,
                               "slot": slots[supply] + 1 if supply in slots else None,
                               "address": binding.get("visa_address") or "", "bound": bool(binding),
                               "identity": self._identity(supply, binding),
                               "channels": channels}
        return records

    def _identity(self, supply, binding):
        source = self._sources.get(supply, {})
        return supply_identity_text(
            source.get("label") or binding.get("label") or supply,
            source.get("model") or binding.get("model"),
            source.get("full_code") or binding.get("full_code"),
            source.get("device_key") or binding.get("device_key"),
        )

    def _fields(self, supply, channel):
        if self.wizard.page == "power" and self.state["editable"] and not self.wizard.write_block_reason():
            return self.power_config_widgets.get(supply, {}).get("channels", {}).get(channel)
        return None

    def _edited(self):
        self._error = ""
        self.fragment_changed.emit()
        self.changed.emit()

    @Slot(str, str, str, str)
    def edit(self, supply, channel, key, text):
        fields = self._fields(supply, channel)
        if fields and key in _NUMERIC and self._mode((supply, channel)) != "off":
            fields[key].setText(text)
            self._edited()
            if self._host_input_changed is not None:
                self._host_input_changed()

    @Slot(str, str, str)
    def role(self, supply, channel, mode):
        if not self._fields(supply, channel) or mode not in ("off", "dut", "driver"):
            return
        if mode != "off" and supply not in self._choices:
            return
        route = (supply, channel)
        target = self._editors.get(mode)
        if target is not None and (not target.is_active or not target.set_route_checked(route, True)):
            return
        for editor in self._editors.values():
            if editor is not target:
                editor.set_route_checked(route, False)
        if mode != "dut":
            self._set_calibration(route, False)
        self._sync_drains_to_dut_calibration()
        self._edited()

    def _set_calibration(self, route, checked):
        drains = [(item["supply_id"], item["channel"]) for item in self.read_drain_channels()]
        drains = [value for value in drains if value != route]
        if checked:
            if self._mode(route) != "dut":
                return
            drains.append(route)
        selected = set(drains)
        ordered = []
        for supply in [*self._supplies, *self.power_config_widgets]:
            for channel in POWER_SUPPLY_CHANNELS:
                candidate = (supply, channel)
                if candidate in selected and candidate not in ordered:
                    ordered.append(candidate)
        ordered.extend(value for value in drains if value not in ordered)
        self.plans.select_drain_routes([{"supply_id": supply, "channel": channel} for supply, channel in ordered])

    @Slot(str, str, str, bool)
    def toggle(self, supply, channel, kind, enabled):
        fields = self._fields(supply, channel)
        route = (supply, channel)
        if not fields or self._mode(route) == "off":
            return
        if kind == "calibration":
            if self._mode(route) != "dut":
                return
            selected = {
                (item["supply_id"], item["channel"])
                for item in self.read_drain_channels()
            }
            selected.discard(route)
            if enabled:
                selected.add(route)
            self.plans.select_drain_routes(self._calibration_routes(selected))
        elif kind in ("voltage", "current"):
            fields[kind + "_protection_enabled"].setChecked(enabled)
        else:
            return
        self._edited()

    @Slot(str, str, int)
    def order(self, supply, channel, index):
        route = (supply, channel)
        if self._fields(supply, channel):
            editor = self._editors.get(self._mode(route))
            if editor and editor.set_route_order(route, index + 1):
                self._edited()

    @Slot(str)
    def request(self, action):
        if self.wizard.page != "power" or self._finalizing:
            return
        if action == "back":
            if self.wizard.run_edit_block_reason():
                self.wizard.returnToWelcome()
            else:
                self.wizard.show_page("rack")
        elif action == "next":
            errors = self.input_errors()
            if errors:
                self._show_error("；".join(errors.values()))
            else:
                self.wizard.show_page("test")
