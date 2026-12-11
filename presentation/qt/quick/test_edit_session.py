"""Python-owned test parameter editor for the independent window."""

from copy import deepcopy
import math

from PySide6.QtCore import QObject, Property, Signal, Slot

from ..run_flow_state import RunFlowState
from ..config_form_adapter import ConfigurationFormAdapter
from ..config_form_bindings import effective_device_bindings, power_supply_binding_problems
from ..configuration_fields import (
    POWER_RANGE_DBM,
    POWER_STEP_RANGE_DB,
    SCAN_FIELDS,
    TEST_FIELDS,
    form_field_labels,
)
from ..config_projection import (
    ATTENUATOR_TYPES, COMPRESSION_TYPES, POWER_SCAN_FIELDS, power_scan_plan_values,
)
from ..frequency_scan_preview import preview_frequency_scan
from ..frequency_sweep import FrequencySweepError, parse_extra_frequencies
from ..power_scan_preview import preview_power_scan_plans
from .edit_fields import NumberField, Selection, TextField


class ScanRow:
    def __init__(self, values):
        for key, limits, value in zip(POWER_SCAN_FIELDS, (POWER_RANGE_DBM, POWER_STEP_RANGE_DB, POWER_RANGE_DBM), values):
            field = NumberField(*limits)
            field.setValue(value)
            setattr(self, key, field)

    def values(self):
        return tuple(getattr(self, key).value() for key in POWER_SCAN_FIELDS)


class TestEditSession(QObject):
    changed = Signal()
    runStatusChanged = Signal()
    form_changed = Signal()
    device_selection_finished = Signal(object, str)

    def __init__(self, wizard, view_model):
        super().__init__(wizard)
        self.wizard = wizard
        self.view_model = view_model
        self.freq_start = NumberField(0, 1000, 6)
        self.freq_step = NumberField(0.000001, 1000, 6)
        self.freq_stop = NumberField(0, 1000, 6)
        self.freq_extra = TextField()
        self.max_input_power = NumberField(0, 50)
        self.driver_gain = TextField()
        self.driver_max_input_power = TextField()
        self.compression_combo = Selection(COMPRESSION_TYPES)
        self.attenuator_combo = Selection(ATTENUATOR_TYPES)
        self.read_only_reason = None
        self.simulation_reason = None
        self._finalizing = False
        self._clean = None
        self.apply_config({})

    def form_adapter(self):
        return ConfigurationFormAdapter(self, on_error=self.show_error)

    def apply_config(self, config):
        self.config = self.form_adapter().apply_configuration(config)
        self._update_power_scan_input_limits()
        self.device_bindings = effective_device_bindings(config)
        self._error = ""
        self.mark_clean()
        self.changed.emit()

    def read_configuration_form(self, base=None):
        return self.form_adapter().read_form(base)

    def build_config(self, base=None):
        return self.read_configuration_form(base).document

    def reset_power_scan_plans(self):
        self.apply_power_scan_plans(None)

    def apply_power_scan_plans(self, source):
        values, error = power_scan_plan_values(source)
        self.power_scan_plan_rows = [ScanRow(value) for value in values]
        self._update_power_scan_input_limits()
        self.power_scan_import_error = error
        return error

    def _text_fields(self):
        fields = {key: getattr(self, key) for key, _label in TEST_FIELDS}
        for index, row in enumerate(self.power_scan_plan_rows):
            fields.update({f"scan_{index}_{key}": getattr(row, key) for key in POWER_SCAN_FIELDS})
        return fields

    def capture_edit_state(self):
        names = (
            "config", "device_bindings", "power_scan_plan_rows", "frequency_import_error",
            "power_scan_import_error", "test_mode_enabled", "_error", "_clean",
        )
        return (deepcopy({name: getattr(self, name) for name in names}),
                deepcopy({key: value.__dict__ for key, value in self._text_fields().items()}),
                self.compression_combo.index, self.attenuator_combo.index)

    def restore_edit_state(self, snapshot):
        attributes, fields, compression, attenuator = snapshot
        for name, value in attributes.items():
            setattr(self, name, value)
        for key, field in self._text_fields().items():
            field.__dict__.update(fields[key])
        self.compression_combo.index = compression
        self.attenuator_combo.index = attenuator
        self.changed.emit()

    def mark_clean(self):
        self._clean = (self.fields, self.compression_combo.index, self.attenuator_combo.index)

    def is_dirty(self):
        return self._clean != (self.fields, self.compression_combo.index, self.attenuator_combo.index)

    def set_test_mode(self, enabled):
        self.test_mode_enabled = bool(enabled)
        self.changed.emit()

    def driver_mode_requested(self):
        return self.test_mode_enabled

    def set_run_status(self, text):
        self.view_model.set_run_status(text)
        self.runStatusChanged.emit()
        self.changed.emit()

    def set_read_only(self, reason):
        self.read_only_reason = reason
        self.changed.emit()

    def set_simulation_mode(self, _active, reason):
        self.simulation_reason = reason
        self.changed.emit()

    def set_finalizing(self, active):
        self._finalizing = active
        self.changed.emit()

    def set_connection_cancelling(self):
        self.changed.emit()

    def show_error(self, message):
        self._error = message
        self.changed.emit()

    show_power_validation_error = show_error

    def validate(self):
        errors = [*self.input_errors().values(), *power_supply_binding_problems(self.device_bindings)]
        return self.form_adapter().report_errors(errors or self.form_adapter().validation_errors())

    def input_errors(self):
        fields = self._text_fields()
        labels = dict(TEST_FIELDS)
        for index in range(self.scanCount):
            labels.update({f"scan_{index}_{key}": f"计划 {index + 1} {label}" for key, label in SCAN_FIELDS})
        errors = {
            key: f"{labels[key]} 需要输入范围内的数值，最多 {field.decimals} 位小数"
            for key, field in fields.items() if isinstance(field, NumberField) and field.number() is None
        }
        if self.test_mode_enabled:
            for key in ("driver_gain", "driver_max_input_power"):
                try:
                    valid = math.isfinite(float(fields[key].text()))
                except ValueError:
                    valid = False
                if not valid:
                    errors[key] = f"{labels[key]} 需要输入有效数值"
        if self.frequency_import_error:
            errors.setdefault("freq_extra", self.frequency_import_error)
        if self.power_scan_import_error:
            errors["scan_import"] = self.power_scan_import_error
        try:
            parse_extra_frequencies(self.freq_extra.text())
        except FrequencySweepError as error:
            errors["freq_extra"] = str(error)
        return errors

    def edited_input_errors(self):
        return self.input_errors() if self.is_dirty() else {}

    @Property(int, notify=changed)
    def scanCount(self):
        return len(self.power_scan_plan_rows)

    @Property("QVariantMap", notify=changed)
    def fields(self):
        return {key: field.text() for key, field in self._text_fields().items()}

    @Property("QVariantMap", notify=changed)
    def invalid(self):
        return dict.fromkeys(self.input_errors(), True)

    @Property("QVariantMap", constant=True)
    def choices(self):
        return {"compression": list(COMPRESSION_TYPES), "attenuator": list(ATTENUATOR_TYPES)}

    @Property("QVariantMap", constant=True)
    def labels(self):
        """可见字段标签：与混合入口表单同源于 configuration_fields。"""
        return form_field_labels()

    @Property("QVariantMap", notify=changed)
    def previews(self):
        errors = self.input_errors()
        freq_errors = [message for key, message in errors.items() if key.startswith("freq_")]
        frequency = preview_frequency_scan(
            self.freq_start.value(), self.freq_stop.value(), self.freq_step.value(), self.freq_extra.text(),
            import_error="；".join(freq_errors) or None,
        )
        scan = preview_power_scan_plans(
            [tuple(getattr(row, key).number() for key in POWER_SCAN_FIELDS) for row in self.power_scan_plan_rows],
            self.max_input_power.number(),
        )
        return {
            "frequency": "" if freq_errors else frequency.row_text, "frequencySummary": frequency.summary,
            "frequencyDetail": frequency.summary_tooltip, "frequencyWarning": frequency.summary_tone == "warning",
            "scan": [row.text for row in scan.rows], "scanTips": [row.tooltip for row in scan.rows],
            "scanWarning": [row.tone == "warning" for row in scan.rows],
            "scanSummary": self.power_scan_import_error or scan.summary, "scanDetail": scan.summary_tooltip,
            "summaryWarning": bool(self.power_scan_import_error) or scan.summary_tone == "warning",
            "rebuild": bool(self.power_scan_import_error),
        }

    @Property("QVariantMap", notify=changed)
    def state(self):
        coordinator = self.wizard.coordinator
        # The coordinator is the source of connection/cleanup state.
        cleanup = coordinator.state is RunFlowState.MANUAL_CLEANUP_REQUIRED
        recovering = coordinator.instrument_recovery_in_progress()
        reconnect = coordinator.can_reconnect_current_run()
        cancelling = self._finalizing and coordinator.connection_cancelling
        return {
            "driver": self.test_mode_enabled,
            "readOnly": self.read_only_reason or self.wizard.run_edit_block_reason() or "",
            "simulation": self.simulation_reason or "", "editable": self._editable(),
            "back": not self._finalizing and not cleanup,
            "returnToMeasurement": self.wizard.can_return_to_measurement(),
            "finalize": self.can_finalize(),
            "cleanupRequired": cleanup, "recovering": recovering,
            "finalizeText": "重新连接仪器" if reconnect else "进入仿真运行" if self.simulation_reason else "连接仪器",
            "finalizeTip": "", "status": "正在取消连接…" if cancelling else self.view_model.run_status,
            "connecting": self._finalizing or recovering, "cancelling": cancelling, "error": self._error,
            "compression": self.compression_combo.index, "attenuator": self.attenuator_combo.index,
        }

    def _editable(self):
        return not (self._finalizing or self.wizard.write_block_reason())

    def can_finalize(self):
        coordinator = self.wizard.coordinator
        return (
            not (self.read_only_reason or self._finalizing)
            and (not self.wizard.run_edit_block_reason() or coordinator.can_reconnect_current_run())
        )

    def _edited(self):
        self._error = ""
        self.form_changed.emit()
        self.changed.emit()

    @Slot(str, str)
    def edit(self, key, text):
        field = self._text_fields().get(key)
        if self.wizard.page == "test" and self._editable() and field is not None and field.text() != text:
            if key.startswith("freq_"):
                self.frequency_import_error = None
            field.setText(text)
            if key == "max_input_power":
                self._update_power_scan_input_limits()
            self._edited()

    def _update_power_scan_input_limits(self):
        maximum = self.max_input_power.number()
        if maximum is None:
            return
        for row in self.power_scan_plan_rows:
            row.start_power.setMaximum(maximum)
            row.stop_power.setMaximum(maximum)

    @Slot(str, int)
    def choose(self, key, index):
        combo = {"compression": self.compression_combo, "attenuator": self.attenuator_combo}.get(key)
        if self.wizard.page == "test" and self._editable() and combo is not None and 0 <= index < len(combo.choices):
            combo.index = index
            self._edited()

    @Slot(str, int)
    def scanAction(self, action, index):
        if self.wizard.page != "test" or not self._editable():
            return
        if action == "add":
            _, step, stop = self.power_scan_plan_rows[-1].values()
            row = ScanRow((stop, step, stop))
            maximum = self.max_input_power.number()
            if maximum is not None:
                row.start_power.setMaximum(maximum)
                row.stop_power.setMaximum(maximum)
            self.power_scan_plan_rows.append(row)
        elif action == "remove" and self.scanCount > 1 and 0 <= index < self.scanCount:
            self.power_scan_plan_rows.pop(index)
        elif action == "rebuild":
            self.power_scan_import_error = None
        else:
            return
        self._edited()

    @Slot(str)
    def request(self, action):
        if self.wizard.page != "test":
            return
        if action == "cancel" and self._finalizing:
            self.wizard.connection.cancel()
        elif action == "retryCleanup" and self.state["cleanupRequired"] and not self.state["connecting"]:
            self.wizard.report_message("")
            self.wizard.connection.retry_cleanup()
        elif action == "recoverConnection" and self.state["cleanupRequired"] and not self.state["connecting"]:
            self.wizard.report_message("")
            self.wizard.connection.recover_instrument_connection()
        elif action == "back" and self.state["back"]:
            self.wizard.show_page("power")
        elif action == "returnToMeasurement":
            self.wizard.return_to_measurement()
        elif action == "save" and self._editable():
            self.wizard.open_snapshot_name()
        elif action == "finalize" and self.state["finalize"]:
            self.wizard.finalize()
