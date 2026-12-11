"""Qt Quick access to the existing channel, plan and drain editor."""

import math

from PySide6.QtCore import QObject, Property, Signal, Slot
from PySide6.QtGui import QValidator

from ..power_card_model import CHANNEL_NAMES


class PowerFormBinding(QObject):
    changed = Signal()
    suppliesChanged = Signal()

    def __init__(self, page, parent):
        super().__init__(parent)
        self._page = page
        self._ids = []
        self._pending = {}
        self._error = ""
        page.form_projected.connect(self.refresh)
        page.fragment_changed.connect(self.refresh)
        page.driver_mode_changed.connect(self.refresh)
        page.configuration_loaded.connect(self.reset)
        page.validation_failed.connect(self.show_error)
        self.refresh()

    @Slot()
    def reset(self):
        self._pending.clear()
        self._error = ""

    @Slot()
    def refresh(self):
        cells = sorted(self._page.card_wall.cards(), key=lambda cell: cell.slot)
        ids = [cell.supply_id for cell in cells]
        self._pending = {key: value for key, value in self._pending.items() if key[0] in ids}
        if ids != self._ids:
            self._ids = ids
            self.suppliesChanged.emit()
        self.changed.emit()

    @Slot(str)
    def show_error(self, message):
        self._error = message
        self.changed.emit()

    @Property("QStringList", notify=suppliesChanged)
    def supplies(self):
        return self._ids

    @Property("QVariantMap", notify=changed)
    def state(self):
        page = self._page
        return {
            "driver": page.test_mode_enabled,
            "editable": self._editable(),
            "readOnly": page.read_only_notice.text(),
            "back": not page.back_btn.isHidden(),
            "navigable": not page._finalizing,
            "error": self._error,
        }

    @Property("QVariantMap", notify=changed)
    def devices(self):
        page = self._page
        bindings = page._power_supply_choices()
        records = {}
        for cell in page.card_wall.cards():
            data = cell.data
            card = page.card_wall.supply_card(cell.supply_id)
            channels = {}
            for name in CHANNEL_NAMES:
                setting = data.channel(name)
                controls = card.channel_controls(name)
                channels[name] = {
                    "mode": setting.mode,
                    "enabled": setting.enabled,
                    "voltageProtection": setting.voltage_protection_enabled,
                    "currentProtection": setting.current_protection_enabled,
                    "calibration": setting.efficiency_calibration_enabled,
                    "order": (setting.power_order or 1) - 1,
                    "orders": [str(i) for i in range(1, setting.power_order_count + 1)],
                }
                channel = channels[name]
                for key in ("voltage", "current", "power_on_delay"):
                    pending = self._pending.get((cell.supply_id, name, key))
                    channel[key] = pending[0] if pending is not None else f"{controls[key].value():g}"
                    channel[key + "Invalid"] = setting.enabled and pending is not None and not pending[1]
            binding = bindings.get(cell.supply_id, {})
            records[cell.supply_id] = {
                "label": data.code or cell.supply_id,
                "model": data.model or "",
                "slot": cell.slot + 1,
                "bound": bool(binding),
                "address": binding.get("visa_address") or "",
                "channels": channels,
            }
        return records

    def _editable(self):
        return not (self._page.read_only_reason or self._page._finalizing)

    def _card(self, supply, channel):
        if not self._editable() or channel not in CHANNEL_NAMES:
            return None
        return self._page.card_wall.supply_card(supply)

    def input_errors(self):
        labels = {"voltage": "电压", "current": "电流", "power_on_delay": "上电间隔"}
        errors = {}
        for (supply, channel, key), (_, valid) in self._pending.items():
            card = self._page.card_wall.supply_card(supply)
            if not valid and card is not None and card.channel_enabled(channel):
                path = f"instruments.power_supplies.{supply}.channels.{channel}.{key}"
                errors[path] = f"{supply} {channel} {labels[key]}需要输入有效数值"
        return errors

    def capture_input(self):
        return self._pending.copy(), self._error

    def restore_input(self, state):
        self._pending, self._error = state
        self.refresh()

    @Slot(str, str, str, str)
    def edit(self, supply, channel, key, value):
        card = self._card(supply, channel)
        if card is None or not card.channel_enabled(channel):
            return
        if key not in ("voltage", "current", "power_on_delay"):
            return
        self._error = ""
        field = card.channel_controls(channel)[key]
        parsed, _, _ = field.validate(value, len(value))
        acceptable = parsed is QValidator.State.Acceptable
        self._pending[supply, channel, key] = value, acceptable
        if acceptable:
            number = field.valueFromText(value)
            if math.isfinite(number):
                field.setValue(number)
        self._page.input_changed.emit()
        self.refresh()

    @Slot(str, str, str)
    def role(self, supply, channel, mode):
        card = self._card(supply, channel)
        if card is None or mode not in ("off", "dut", "driver"):
            return
        if mode != "off" and supply not in self._page.get_enabled_power_supplies():
            return
        if mode == "driver" and not self._page.test_mode_enabled:
            return
        self._error = ""
        card.set_channel_mode(channel, mode, animate=False, emit=True)

    @Slot(str, str, str, bool)
    def toggle(self, supply, channel, kind, enabled):
        card = self._card(supply, channel)
        if card is None or not card.channel_enabled(channel):
            return
        self._error = ""
        if kind == "calibration":
            card.set_efficiency_calibration(channel, enabled, emit=True)
        elif kind in ("voltage", "current"):
            card.protection_check(channel, kind).setChecked(enabled)

    @Slot(str, str, int)
    def order(self, supply, channel, index):
        card = self._card(supply, channel)
        if card is None or not card.channel_enabled(channel):
            return
        count = card.data.channel(channel).power_order_count
        if 0 <= index < count:
            self._error = ""
            self._page._on_card_order_changed(supply, channel, index + 1)

    @Slot(str)
    def request(self, action):
        page = self._page
        if page._finalizing:
            return
        if action == "back" and not page.back_btn.isHidden():
            page.back_requested.emit()
        elif action == "next":
            errors = self.input_errors()
            if errors:
                page.validation_failed.emit("；".join(errors.values()))
            else:
                page.next_requested.emit()
