"""Qt Quick bindings for the existing configuration form projection."""

import math

from PySide6.QtCore import QObject, Property, Qt, Signal, Slot

from ..config_form_state import driver_gain_value, driver_max_input_power_value
from ..configuration_fields import SCAN_FIELDS, TEST_FIELDS, form_field_labels
from ..frequency_sweep import FrequencySweepError, parse_extra_frequencies
from ..input_controls import NumericTextField
from .host import QuickHost
from .theme import quick_theme

WIZARD_THEME = quick_theme()


def mount_form(page, component, adapter):
    host = QuickHost(page)
    host.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    binding = adapter(page, host)
    # 主题由 QuickHost 统一注入（quick_theme），这里不再各传一份只有颜色令牌的字典。
    host.load_component(component, {"form": binding})
    return host, binding


class TestFormBinding(QObject):
    changed = Signal()
    rowsChanged = Signal()

    def __init__(self, page, parent):
        super().__init__(parent)
        self._page = page
        self._error = ""
        self._rows = 0
        page.form_projected.connect(self.refresh)
        page.form_changed.connect(self.refresh)
        page.validation_failed.connect(self.show_error)
        # Frequency previews are recomputed from the committed numeric value, which
        # updates the native labels after ``textChanged`` already fired.  Subscribe
        # after the page's own slots so the QML surface sees the refreshed text and
        # warning tone in the same edit.
        for key in ("freq_start", "freq_step", "freq_stop"):
            getattr(page, key).valueChanged.connect(self.refresh)
        page.freq_extra.textChanged.connect(self.refresh)
        self.refresh()

    def clear_error(self):
        self._error = ""

    def capture_input(self):
        return self._error

    def restore_input(self, error):
        self._error = error

    @Slot()
    def refresh(self):
        count = len(self._page.power_scan_plan_rows)
        if count != self._rows:
            self._rows = count
            self.rowsChanged.emit()
        self.changed.emit()

    @Slot(str)
    def show_error(self, message):
        self._error = message
        self.changed.emit()

    @Property(int, notify=rowsChanged)
    def scanCount(self):
        return self._rows

    @Property("QVariantMap", notify=changed)
    def fields(self):
        return {key: field.text() for key, field in self._page.text_fields().items()}

    @Property("QVariantMap", notify=changed)
    def previews(self):
        page = self._page
        errors = self.input_errors()
        previews = {
            "frequency": page.freq_preview.text(),
            "frequencySummary": page.freq_summary.text(),
            "frequencyDetail": page.freq_summary.toolTip(),
            "frequencyWarning": page.freq_summary.property("tone") == "warning",
            "scan": [row.preview.text() for row in page.power_scan_plan_rows],
            "scanTips": [row.preview.toolTip() for row in page.power_scan_plan_rows],
            "scanWarning": [row.preview.property("tone") == "warning"
                            for row in page.power_scan_plan_rows],
            "scanSummary": page.power_scan_summary.text(),
            "scanDetail": page.power_scan_summary.toolTip(),
            "summaryWarning": page.power_scan_summary.property("tone") == "warning",
            "rebuild": bool(page.power_scan_import_error),
        }
        frequency_errors = [message for key, message in errors.items() if key.startswith("freq_")]
        if frequency_errors:
            previews.update(
                frequency="",
                frequencySummary="；".join(frequency_errors),
                frequencyDetail="\n".join(frequency_errors),
                frequencyWarning=True,
            )
        scan_errors = []
        for index in range(self._rows):
            row_errors = [message for key, message in errors.items() if key.startswith(f"scan_{index}_")]
            if row_errors:
                previews["scan"][index] = "；".join(row_errors)
                previews["scanTips"][index] = "\n".join(row_errors)
                previews["scanWarning"][index] = True
                scan_errors.extend(row_errors)
        if "max_input_power" in errors:
            scan_errors.append(errors["max_input_power"])
        if scan_errors:
            previews.update(
                scanSummary="请修正扫描计划输入后查看总点数",
                scanDetail="\n".join(scan_errors),
                summaryWarning=True,
            )
        return previews

    @Property("QVariantMap", notify=changed)
    def state(self):
        page = self._page
        return {
            "driver": page.test_mode_enabled,
            "readOnly": page.read_only_notice.text(),
            "simulation": page.simulation_notice.text() if page._simulation_mode else "",
            "editable": self._editable(),
            "back": not page._finalizing and not page._connection_recovering,
            "finalize": page.finalize_run_btn.isEnabledTo(page) and not page._cleanup_required,
            "cleanupRequired": page._cleanup_required,
            "finalizeText": page.finalize_run_btn.text(),
            "finalizeTip": page.finalize_run_btn.toolTip(),
            "status": "正在取消连接…" if page._connection_cancelling else
                      "正在连接仪器…" if page._finalizing else
                      "正在恢复仪器连接并清理…" if page._connection_recovering else page.view_model.run_status,
            "connecting": page._finalizing or page._connection_recovering,
            "cancelling": page._connection_cancelling,
            "error": self._error,
            "compression": page.compression_combo.currentIndex(),
            "attenuator": page.attenuator_combo.currentIndex(),
        }

    @Property("QVariantMap", constant=True)
    def choices(self):
        return {
            key: [combo.itemText(index) for index in range(combo.count())]
            for key, combo in (("compression", self._page.compression_combo),
                               ("attenuator", self._page.attenuator_combo))
        }

    @Property("QVariantMap", constant=True)
    def labels(self):
        """可见字段标签：与 Widgets 表单、独立会话同源于 configuration_fields。"""
        return form_field_labels()

    @Property("QVariantMap", notify=changed)
    def invalid(self):
        return dict.fromkeys(self.input_errors(), True)

    def input_errors(self):
        fields = self._page.text_fields()
        labels = list(TEST_FIELDS)
        for index in range(len(self._page.power_scan_plan_rows)):
            labels.extend((f"scan_{index}_{key}", f"计划 {index + 1} {label}")
                          for key, label in SCAN_FIELDS)
        errors = {key: f"{label} 需要输入有效数值" for key, label in labels
                  if isinstance(fields[key], NumericTextField) and not fields[key].has_valid_number()}
        try:
            parse_extra_frequencies(fields["freq_extra"].text())
        except FrequencySweepError as error:
            errors["freq_extra"] = str(error)
        if self._page.test_mode_enabled:
            for key, parser in (("driver_gain", driver_gain_value),
                                ("driver_max_input_power", driver_max_input_power_value)):
                value = parser(fields[key].text())
                if not isinstance(value, float) or not math.isfinite(value):
                    errors[key] = f"{dict(TEST_FIELDS)[key]} 需要输入有效数值"
        return errors

    def _editable(self):
        page = self._page
        return not (page.read_only_reason or page._simulation_mode or page._finalizing)

    @Slot(str, str)
    def edit(self, key, text):
        field = self._page.text_fields().get(key)
        if self._editable() and field is not None:
            self._error = ""
            if key.startswith("freq_") and field.text() != text:
                self._page.frequency_import_error = None
                if isinstance(field, NumericTextField):
                    self._page._refresh_frequency_preview()
            field.setText(text)

    @Slot(str, int)
    def choose(self, key, index):
        combo = {"compression": self._page.compression_combo,
                 "attenuator": self._page.attenuator_combo}.get(key)
        if self._editable() and combo is not None and 0 <= index < combo.count():
            self._error = ""
            combo.setCurrentIndex(index)

    @Slot(str, int)
    def scanAction(self, action, index):
        if not self._editable():
            return
        self._error = ""
        page = self._page
        if action == "add":
            page.add_power_scan_plan()
        elif action == "rebuild":
            page.rebuild_power_scan_plans()
        elif action == "remove" and 0 <= index < self._rows:
            page.remove_power_scan_plan(page.power_scan_plan_rows[index])

    @Slot(str)
    def request(self, action):
        page = self._page
        if not page.isVisible():
            return
        if action == "cancel" and page._finalizing and not page._connection_cancelling:
            page.cancel_connection_requested.emit()
            return
        if page._finalizing:
            return
        if action == "retryCleanup" and page._cleanup_required and not page._connection_recovering:
            page.retry_cleanup_requested.emit()
        elif action == "recoverConnection" and page._cleanup_required and not page._connection_recovering:
            page.recover_connection_requested.emit()
        elif action == "back":
            page.power_step_requested.emit()
        elif action == "save":
            self.clear_error()
            self.refresh()
            page.request_save()
        elif action == "finalize":
            self.clear_error()
            self.refresh()
            page.request_finalize_run()
