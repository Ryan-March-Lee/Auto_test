"""Persistent Python controls for a measurement stage in the independent window."""

from collections.abc import Mapping
from itertools import zip_longest
from math import isfinite

from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot

from application.dto import AmplifierMeasurementResult, DriverPowerMappingMeasurementResult
from domain.measurement.values import Frequency

from ..archival_page import ArchivalPageMixin
from ..cable_loss_projection import CABLE_LABELS, CableLossProjection, cable_loss_rows
from ..calibration_selection import (
    CABLE_LOSS_KEY,
    DRIVER_MAPPING_KEY,
    DRIVER_UNUSED_DETAIL,
    CalibrationSelection,
)
from ..connection_diagram_model import cable_loss_path2_diagram_type
from ..controller_binding import PageControllerBindingMixin
from ..history_view_model import result_plot_series
from ..measurement_console_model import (
    CheckState,
    ConsoleCheck,
    archive_check,
    run_session_check,
    run_started_text,
    wiring_check,
)
from ..measurement_controls import MeasurementAction, MeasurementControlPresenter
from ..measurement_page_session import MeasurementPageSession
from ..measurement_start_facade import MeasurementStartFacade, StartMeasurementRequest
from ..measurement_state import MeasurementKind, MeasurementStatus
from ..realtime_buffer import RealtimeMeasurementBuffer, normalize_frequency
from ..realtime_page import format_latest_number
from ..plot_figure import ALL_PANELS, CABLE_LOSS_PANELS, DRIVER_MAPPING_PANELS, compression_target_bands
from ..recovery_progress import RecoveryProgressWindow
from ..stage_summary import frequency_headline
from .measurement_controls_adapter import ControlAdapter
from .measurement_session_adapter import QuickCalibrationSelectionAdapter
from .plot import QuickPlot


class MeasurementSession(ArchivalPageMixin, PageControllerBindingMixin, QObject):
    consoleChanged = Signal()
    resultChanged = Signal()
    archivalChanged = Signal()
    loadToolTipChanged = Signal()

    def __init__(self, workspace, kind, diagram, title):
        QObject.__init__(self, workspace)
        PageControllerBindingMixin.__init__(self)
        self.workspace = workspace
        self.kind = kind
        self._diagram = diagram
        self._title = title
        self._page_session = MeasurementPageSession(kind)
        self._start_pending = False
        self._submitting = False
        self._launch_events = None
        self._controls = ControlAdapter(self, {})
        self._controls.action_requested.connect(self._act)
        self._presenter = MeasurementControlPresenter(kind, (MeasurementAction.START, MeasurementAction.STOP))
        coordinator = workspace.coordinator
        self._start_facade = MeasurementStartFacade(config_path_provider=coordinator.measurement_session.measurement_config_path)
        self._start_facade.set_stage_start_reason_provider(
            coordinator.measurement_session.measurement_stage_start_reason
        )
        self._log_callback = workspace.wizard.add_log_message
        self._error_callback = lambda message: workspace.wizard.report_warning("测量", message)
        self._setup_archival(kind, location_provider=coordinator.measurement_session.archival_location,
                             run_id_provider=coordinator.measurement_session.current_run_id)

    controls = Property(QObject, lambda self: self._controls, constant=True)
    title = Property(str, lambda self: self._title, constant=True)
    key = Property(str, lambda self: self.kind.value, constant=True)
    loadToolTip = Property(str, lambda self: self.load_tooltip_text(), notify=loadToolTipChanged)
    result = Property("QVariantMap", lambda self: self._result, notify=resultChanged)

    def load_tooltip_text(self):
        return ""

    @Property(str, notify=archivalChanged)
    def archivalText(self):
        summary = self._archival_summary
        return f"{summary.headline}：{summary.detail}" if summary else ""

    @Property(str, notify=archivalChanged)
    def archivalBannerText(self):
        summary = self._archival_summary
        return self.archivalText if summary and summary.can_regenerate and summary.run_id else ""

    def _show_archival_summary(self, summary):
        super()._show_archival_summary(summary)
        self.archivalChanged.emit()

    def _clear_archival_summary(self):
        super()._clear_archival_summary()
        self.archivalChanged.emit()

    def input_checks(self):
        return ()

    def update_activity(self, active):
        result = getattr(self, "_result", None)
        if result is None or result.get("active") == active:
            return
        self._result = {**result, "active": active}
        self.resultChanged.emit()

    @Property("QVariantMap", notify=consoleChanged)
    def console(self):
        coordinator = self.workspace.coordinator
        run_id = coordinator.measurement_session.current_run_id()
        directory = self._archival_directory(run_id)
        archive_configured = self._archival_location_provider is not None
        ready = coordinator.measurement_session.measurement_session_ready()
        checks = (
            ConsoleCheck(
                "执行会话",
                CheckState.READY if ready else CheckState.WAITING,
                run_session_check(run_id).detail if ready else coordinator.measurement_session.run_status_text(),
            ),
            *self.input_checks(), wiring_check(),
            archive_check(directory, configured=archive_configured),
        )
        return {"runId": run_id or "", "started": run_started_text(run_id) or "",
                "directory": directory or "", "archiveConfigured": archive_configured,
                "checks": [
                    {"label": item.label, "state": item.state.value, "detail": item.detail} for item in checks
                ]}

    def _connect_controller_signals(self, controller):
        signals = controller.signals
        self._connect_archival_signals(controller)
        self._connect_signal(signals.state_changed, self._state_changed)
        self._connect_signal(signals.error, self._on_error)
        self._connect_signal(signals.stopped, self._on_stopped)
        self._connect_signal(signals.finished, self._on_finished)
        self.refresh_controls()

    def _act(self, action):
        if self._closed or self.workspace.stage != self.kind.value or self.workspace.dialog_blocked():
            return
        if action == "start" and not self.controller.is_busy and not self._start_pending and not self._submitting:
            self.start()
        elif action == "stop" and self._controls.canStop:
            self.stop()
        elif action == "load" and self._controls.canLoad:
            self.load()
        elif action == "diagram":
            self.workspace.wiring.open(self.diagram(view_only=True), f"{self._title}连接图")

    def diagram(self, *, view_only=False):
        return self._diagram

    def load(self):
        raise NotImplementedError

    def _request(self):
        return StartMeasurementRequest.from_session(
            self.kind, self.workspace.coordinator.measurement_session.resolve_measurement_session(),
        )

    def start_block_reason(self):
        return None

    def _preflight_start(self):
        reason = self.workspace.stage_start_reason(self.kind, refresh=True) or self.start_block_reason()
        if reason:
            self._error_callback(reason)
            return None
        requested = self._start_facade.preflight(self._request, controller=self.controller)
        if isinstance(requested, StartMeasurementRequest):
            return requested
        requested.report(self._log_callback, self._error_callback)
        return None

    def start(self):
        if not self.workspace.coordinator.measurement_session.measurement_session_ready():
            self._error_callback(self.workspace.coordinator.measurement_session.run_status_text())
            return
        requested = self._preflight_start()
        if requested is None:
            return
        if not self._page_session.request_start(
            controller=self.controller,
            run_id=self._current_run_id(),
            request=requested,
        ):
            return
        self._start_pending = self.workspace.wiring.open(
            self.diagram(), self.start_confirmation_title(), self._confirm_start,
        )
        if not self._start_pending:
            self._page_session.cancel_confirmation()
        self.refresh_controls()

    def start_confirmation_title(self):
        return f"确认{self._title}接线"

    def _revalidate_start(self):
        """接线确认返回后重做 preflight：页面资格、准备状态与启动门禁都重新核对。"""
        if self._closed or self.workspace.stage != self.key:
            return None
        if not self.workspace.coordinator.measurement_session.measurement_session_ready():
            return None
        return self._preflight_start()

    def _confirm_start(self, accepted):
        self._start_pending = False
        self._submitting = True
        try:
            token = self._page_session.confirmation_token
            if not self._page_session.confirm_start(
                accepted,
                token=token,
                controller=self.controller,
                run_id=self._current_run_id(),
                revalidate=self._revalidate_start,
            ):
                return
            decision = self._start_facade.prepare_confirmed(
                token.request, controller=token.controller
            )
            self._log_callback(f"{self._title}现场接线已确认")
            started = self._launch(decision)
            self._page_session.finish_submission(bool(started))
        finally:
            self._submitting = False
            self.refresh_controls()

    def _launch(self, decision):
        # Publish acceptance before replaying events emitted inside worker.start().
        self._launch_events = []

        def start():
            started = decision.launch()
            if started:
                self.clear_results()
            else:
                self._replay_launch_events(accepted=False)
            return started

        try:
            started = self._archival_try_start(start, f"{self._title}未能启动")
            if started:
                self._replay_launch_events(accepted=True)
            return started
        finally:
            self._launch_events = None

    def _replay_launch_events(self, *, accepted):
        events, self._launch_events = self._launch_events, None
        for receive, args in events:
            if accepted or receive == self._on_error:
                receive(*args)

    def _defer_launch_event(self, receive, *args):
        if self._launch_events is None:
            return False
        self._launch_events.append((receive, args))
        return True

    def invalidate_wiring(self):
        self._start_pending = False
        self._page_session.cancel_confirmation()
        self.refresh_controls()

    def refresh_controls(self):
        controller = self.controller
        state = getattr(controller, "state", None)
        own = state is not None and state.kind is self.kind
        status = self.workspace.stage_status(self.kind)
        # Calibrated stages return the command area to idle after the run;
        # the stage rail and recent status still report the terminal outcome.
        if self.kind is not MeasurementKind.CABLE_LOSS and status.is_terminal:
            status = MeasurementStatus.IDLE
        available = self._presenter.availability(state)
        idle = controller is not None and not controller.is_busy and not self._start_pending and not self._submitting
        self._controls.publish(
            start=idle and self.workspace.coordinator.measurement_session.measurement_session_ready()
            and not self._closed and not self.workspace.stage_start_reason(self.kind)
            and available.is_enabled(MeasurementAction.START),
            stop=not self._closed and own and available.is_enabled(MeasurementAction.STOP)
            and status is not MeasurementStatus.STOPPING,
            load=idle and not self._closed,
            status=status,
            confirming=self._page_session.snapshot().confirmation_pending,
        )

    def _state_changed(self, state):
        self._page_session.observe(state)
        if self._start_pending and state.is_active:
            self.workspace.wiring.invalidate()
            self.invalidate_wiring()
        self.refresh_controls()

    def close(self):
        self._page_session.close()
        super().close()

    def stop(self):
        self.controller.stop()

    def _on_error(self, message):
        if self._defer_launch_event(self._on_error, message):
            return
        if self.controller.state.kind is self.kind:
            self.flush_results()
            self._archival_test_failed(message)
            self._error_callback(message)

    def _on_stopped(self, reason):
        if self._defer_launch_event(self._on_stopped, reason):
            return
        if self.controller.state.kind is self.kind:
            self.flush_results()
            self._archival_test_stopped(reason, self._partial_result_path())

    def _on_finished(self):
        if self._defer_launch_event(self._on_finished):
            return
        if self.controller.state.kind is self.kind:
            self.flush_results()
            self._archival_test_finished()

    def _on_archival_progress(self, value):
        if self.controller.state.kind is self.kind and not self._defer_launch_event(self._on_archival_progress, value):
            super()._on_archival_progress(value)

    def show_archival(self, outcome):
        if getattr(outcome, "stage", None) == self.key and not self._defer_launch_event(self.show_archival, outcome):
            super().show_archival(outcome)

    def flush_results(self):
        pass

    def reset(self):
        self.invalidate_wiring()
        self._clear_archival_summary()
        self.clear_results()

    def clear_results(self):
        raise NotImplementedError


class CableLossSession(MeasurementSession):
    def __init__(self, workspace):
        super().__init__(workspace, MeasurementKind.CABLE_LOSS, "cable_loss_path1", "线损测量")
        self._path2_worker = None
        self._path2_run_id = None
        self._points = CableLossProjection()
        self._plot = QuickPlot(self.kind.value, self, CABLE_LOSS_PANELS)
        self._selected_frequency = None
        self._latest_frequency = None
        self._source = ""
        self._result = {}
        self._result_timer = QTimer(self, singleShot=True, interval=QuickPlot.DRAW_INTERVAL_MS)
        self._result_timer.timeout.connect(self.flush_results)
        self._publish_result()

    plot = Property(QObject, lambda self: self._plot, constant=True)

    def _connect_controller_signals(self, controller):
        super()._connect_controller_signals(controller)
        self._connect_signal(controller.signals.step_pause, self._on_step_pause)
        self._connect_signal(controller.signals.data_update, self._receive_point)
        self._connect_signal(controller.signals.result, self._receive_result)

    def diagram(self, *, view_only=False):
        if view_only:
            return cable_loss_path2_diagram_type(
                self.workspace.coordinator.measurement_session.amplifier_driver_mode(), view_only=True,
            )
        return super().diagram()

    def start_confirmation_title(self):
        return "确认线损路径 1 接线"

    def load(self):
        self.workspace.choose_result("cable_loss")

    def _waiting(self, worker):
        state = self.controller.state
        return (worker is not None and self.controller.current_worker is worker
                and state.kind is self.kind and state.status is MeasurementStatus.WAITING_FOR_CONTINUE)

    def _on_step_pause(self, message):
        if self._defer_launch_event(self._on_step_pause, message):
            return
        worker = self.controller.current_worker
        if self._path2_worker is not None or not self._waiting(worker) or self.workspace.closing:
            return
        self._log_callback(message)
        self.flush_results()
        self._path2_worker = worker
        self._path2_run_id = self._current_run_id()
        self.resume_path2()

    def resume_path2(self):
        worker = self._path2_worker
        if (worker is None or not self._waiting(worker) or self.workspace.closing
                or self.workspace.wizard.closeConfirmationOpen or self.workspace.wiring.confirmation):
            return
        run_id = self._path2_run_id
        if self._current_run_id() != run_id:
            self.stop()
            return
        self.workspace.wiring.invalidate()
        if not self.workspace.wiring.open(
            cable_loss_path2_diagram_type(self.workspace.coordinator.measurement_session.amplifier_driver_mode()),
            "确认线损路径 2 接线",
            lambda accepted: self._confirm_path2(worker, run_id, accepted),
        ):
            self.stop()

    def _confirm_path2(self, worker, run_id, accepted):
        if self._path2_worker is not worker:
            return
        self._path2_worker = None
        if not self._waiting(worker):
            return
        if accepted and self._current_run_id() == run_id:
            if not self.controller.continue_cable_loss_stage2() and self._waiting(worker):
                self.controller.stop()
        else:
            self.controller.stop()

    def _state_changed(self, state):
        if self._path2_worker is not None and not self._waiting(self._path2_worker):
            self.workspace.wiring.invalidate()
            self._path2_worker = None
        super()._state_changed(state)

    def invalidate_wiring(self):
        self._path2_worker = None
        super().invalidate_wiring()

    def stop(self):
        self.workspace.wiring.invalidate()
        self.invalidate_wiring()
        super().stop()

    def _receive_point(self, data):
        if self._defer_launch_event(self._receive_point, data):
            return
        if self.controller.state.kind is self.kind and self._points.store(data):
            self._latest_frequency = normalize_frequency(data["frequency"])
            if not self._result_timer.isActive():
                self._result_timer.start()

    def _receive_result(self, reference):
        if reference.kind is not self.kind:
            return
        if self._defer_launch_event(self._receive_result, reference):
            return
        rows = cable_loss_rows(reference.value)
        if rows is None:
            self._error_callback("线损测量结果不是正式结果模型，无法显示")
            return
        for row in rows:
            self._points.store(row)
        if self._latest_frequency is None:
            self._latest_frequency = max(self._points.points, default=None)
        self.flush_results()

    def show_loaded_result(self, reference, *, filename):
        rows = cable_loss_rows(reference.value) if reference.kind is self.kind else None
        if rows is None:
            self._error_callback("线损测量结果不是正式结果模型，无法显示")
            return
        self.clear_results()
        self._clear_archival_summary()
        for row in rows:
            self._points.store(row)
        self._latest_frequency = max(self._points.points, default=None)
        self._source = f"来源文件：{filename}"
        self.flush_results()
        self._log_callback(f"已加载线损测量结果，共 {len(self._points.points)} 个频点")

    def clear_results(self):
        self._result_timer.stop()
        self._points.points.clear()
        self._selected_frequency = None
        self._latest_frequency = None
        self._source = ""
        self._plot.clear_plots()
        self._publish_result()

    def close(self):
        self._result_timer.stop()
        super().close()

    def flush_results(self):
        self._result_timer.stop()
        self._publish_result()
        if self._points.points:
            self._plot.update_plot_snapshot(lambda: {"series": self._points.series()})
            self._plot.flush_pending()

    def _publish_result(self):
        points = self._points.points
        frequencies = sorted(points)
        frequency = self._selected_frequency if self._selected_frequency is not None else self._latest_frequency
        current = points.get(frequency)
        self._result = {
            "frequencies": frequencies,
            "current": current.frequency if current else 0.0,
            "active": (self.workspace.controller.state.kind is self.kind
                       and self.workspace.controller.state.is_active),
            "summary": self._points.summary(),
            "source": self._source,
            "columns": [], "rows": [], "browsing": self._selected_frequency is not None,
            "metrics": [
                {"label": label, "value": f"{current.losses[index]:.3f} dB"
                 if current and index in current.losses else "—"}
                for index, label in enumerate(CABLE_LABELS, 1)
            ],
            "overview": [
                {
                    "label": label,
                    "value": " / ".join(
                        f"{value:.3f}" if value is not None else "—"
                        for value in (stats.maximum, stats.minimum, stats.average)
                    ),
                    "maximum": f"{stats.maximum:.3f}" if stats.maximum is not None else "—",
                    "minimum": f"{stats.minimum:.3f}" if stats.minimum is not None else "—",
                    "average": f"{stats.average:.3f}" if stats.average is not None else "—",
                }
                for label, stats in zip(CABLE_LABELS, self._points.stats(), strict=True)
            ],
        }
        self.workspace.rail.set_summary(self.kind.value, frequency_headline(len(points)) if points else "")
        self.resultChanged.emit()

    @Slot(float)
    def selectFrequency(self, frequency):
        if frequency in self._points.points:
            self._selected_frequency = None if frequency == self._latest_frequency else frequency
            self._publish_result()

    @Slot()
    def followLatest(self):
        self._selected_frequency = None
        self._publish_result()


class CalibratedSession(MeasurementSession):
    frequencyBrowsed = Signal()
    def __init__(self, workspace, kind, diagram, title, panels):
        super().__init__(workspace, kind, diagram, title)
        self._calibration = CalibrationSelection()
        self._calibration_adapter = QuickCalibrationSelectionAdapter(
            owner=title,
            selection=lambda: self._calibration,
            requires_driver_mapping=self.requires_driver_mapping,
        )
        self._buffer = RealtimeMeasurementBuffer()
        self._plot = QuickPlot(kind.value, self, panels)
        self._result = {"overview": [], "metrics": self.readout_metrics({}, ()), "frequencies": [], "current": 0.0,
                        "active": False,
                        "summary": "", "source": "", "columns": [], "rows": [], "browsing": False}
        self._result_timer = QTimer(self, singleShot=True, interval=QuickPlot.DRAW_INTERVAL_MS)
        self._result_timer.timeout.connect(self.flush_results)
        self._target_bands = {}
        self._plot.adapter.previous_requested.connect(self.previous_frequency)
        self._plot.adapter.next_requested.connect(self.next_frequency)
        self._plot.adapter.frequency_selected.connect(self.selectFrequency)

    plot = Property(QObject, lambda self: self._plot, constant=True)

    def _connect_controller_signals(self, controller):
        super()._connect_controller_signals(controller)
        self._connect_signal(controller.signals.data_update, self._receive_point)
        self._connect_signal(controller.signals.result, self._receive_result)

    def _receive_point(self, data):
        if self._defer_launch_event(self._receive_point, data):
            return
        if isinstance(data, Mapping) and self.controller.state.kind is self.kind and self._buffer.store(data):
            self.workspace.coordinator.store_realtime_data(dict(data))
            self._store_live_target_bands(data)
            if not self._result_timer.isActive():
                self._result_timer.start()

    def _receive_result(self, reference):
        if reference.kind is not self.kind:
            return
        if self._defer_launch_event(self._receive_result, reference):
            return
        value = reference.value
        if not isinstance(value, self.result_type):
            self._error_callback(f"{self._title}结果不是正式结果模型，无法显示")
            return
        series, frequencies = result_plot_series(value)
        self.set_archived_target_bands(value)
        for frequency in frequencies:
            record = {"frequency": frequency, **series[str(frequency)]}
            self._buffer.store(record)
        self.flush_results()

    def set_archived_target_bands(self, result):
        pass

    def _store_live_target_bands(self, data):
        pass

    def clear_results(self):
        self._buffer.clear()
        self._target_bands.clear()
        self._plot.clear_plots()
        self.workspace.coordinator.clear_realtime_data()
        self.flush_results()

    def close(self):
        self._result_timer.stop()
        super().close()

    def flush_results(self):
        self._result_timer.stop()
        current = self._buffer.current()
        frequencies = self._buffer.frequencies
        columns = self.result_columns()
        record = current or {}
        sweep = record.get("sweep_data")
        if not isinstance(sweep, Mapping):
            sweep = {}
        series = [sweep.get(key) for key, _, _ in columns]
        series = [values if isinstance(values, (list, tuple)) else () for values in series]
        rows = [
            [f"{value:.3f}" if isinstance(value, (float, int)) and isfinite(value) else "—" for value in row]
            for row in zip_longest(*series, fillvalue=None)
        ]
        metrics = self.readout_metrics(sweep, frequencies)
        self._plot.adapter.set_frequency_navigation(
            frequencies, self._buffer.current_index, self._buffer.user_browsing,
        )
        self._plot.set_target_bands(self._target_bands.get(record.get("frequency"), ()))
        self._plot.update_plot(record)
        self._plot.flush_pending()
        headline = frequency_headline(len(frequencies)) if frequencies else ""
        self.workspace.rail.set_summary(self.kind.value, headline)
        self._result = {
            "frequencies": frequencies, "current": record.get("frequency", 0.0),
            "active": (self.workspace.controller.state.kind is self.kind
                       and self.workspace.controller.state.is_active),
            "metrics": metrics, "overview": [], "summary": headline, "source": "",
            "columns": [f"{label} ({unit})" for _, label, unit in columns],
            "rows": rows, "browsing": self._buffer.user_browsing,
        }
        self.resultChanged.emit()

    def readout_metrics(self, sweep, frequencies):
        return [
            {"label": label, "value": format_latest_number(sweep.get(key), 2 if key == "dc_power" else 1),
             "unit": unit}
            for key, label, unit in self.result_columns()
            if key != "input_power_dut"
        ]

    def previous_frequency(self):
        self._buffer.previous()
        self.flush_results()
        self.frequencyBrowsed.emit()

    def next_frequency(self):
        self._buffer.next()
        self.flush_results()
        self.frequencyBrowsed.emit()

    @Slot(float)
    def selectFrequency(self, frequency):
        index = self._buffer.index_of(frequency)
        if index is not None and self._buffer.select(index):
            self.flush_results()
            self.frequencyBrowsed.emit()

    @Slot()
    def followLatest(self):
        self._buffer.follow_latest()
        self.flush_results()

    def requires_driver_mapping(self):
        return False

    def input_checks(self):
        return self._calibration_adapter.input_checks()

    def start_block_reason(self):
        return self._calibration_adapter.start_block_reason()

    def _request(self):
        return StartMeasurementRequest.from_session(
            self.kind, self.workspace.coordinator.measurement_session.resolve_measurement_session(),
            **self._calibration_adapter.request_fields(),
        )

    @property
    def cable_loss_selection(self):
        return self._calibration.cable_loss

    @property
    def driver_mapping_selection(self):
        return self._calibration.driver_mapping

    def show_loaded_cable_loss(self, *, path, filename, created_at, sha256, size_bytes):
        self._calibration = self._calibration.record(
            CABLE_LOSS_KEY, path=path, filename=filename, created_at=created_at,
            sha256=sha256, size_bytes=size_bytes,
        )
        self._report_selection(self._calibration.cable_loss)

    def show_loaded_driver_mapping(self, *, path, filename, created_at, sha256, size_bytes):
        self._calibration = self._calibration.record(
            DRIVER_MAPPING_KEY, path=path, filename=filename, created_at=created_at,
            sha256=sha256, size_bytes=size_bytes,
        )
        self._report_selection(self._calibration.driver_mapping)

    def _report_selection(self, selection):
        self._log_callback(f"已选择{self._title}的校准输入：{selection.filename}（{selection.created_at}）")
        self.consoleChanged.emit()
        self.loadToolTipChanged.emit()

    def load_tooltip_text(self):
        return self._calibration_adapter.load_tooltip_text()

    def reset(self):
        self._calibration = CalibrationSelection()
        super().reset()
        self.consoleChanged.emit()
        self.loadToolTipChanged.emit()


class DriverMappingSession(CalibratedSession):
    result_type = DriverPowerMappingMeasurementResult

    def __init__(self, workspace):
        super().__init__(workspace, MeasurementKind.DRIVER_MAPPING, "driver_mapping", "驱动映射",
                         DRIVER_MAPPING_PANELS)

    def load(self):
        self.workspace.choose_result("driver_cable_loss")

    def result_columns(self):
        return (("input_power_sg", "输入功率", "dBm"),
                ("output_power_driver", "输出功率", "dBm"), ("gain", "增益", "dB"))

    def readout_metrics(self, sweep, frequencies):
        points = max((len(values) for key in ("input_power_sg", "output_power_driver")
                      if isinstance(values := sweep.get(key), (list, tuple))), default=0)
        return [
            *super().readout_metrics(sweep, frequencies)[:2],
            {"label": "扫频点", "value": str(points) if points else "—", "unit": "点"},
            {"label": "已测频点", "value": str(len(frequencies)) if frequencies else "—", "unit": "个"},
        ]


class AmplifierSession(CalibratedSession):
    result_type = AmplifierMeasurementResult

    def __init__(self, workspace):
        super().__init__(workspace, MeasurementKind.AMPLIFIER, "amplifier_test", "主功放测量", ALL_PANELS)
        self._recovery = RecoveryProgressWindow(
            self, parent_window=lambda: workspace.window, request_stop=self.stop,
            run_id_provider=lambda: workspace.controller.active_run_id,
        )

    def _connect_controller_signals(self, controller):
        self._recovery.clear()
        super()._connect_controller_signals(controller)
        recovery = getattr(controller.signals, "recovery_progress", None)
        if recovery is not None:
            self._connect_signal(recovery, self._on_recovery_progress)

    def _on_recovery_progress(self, event):
        if not self._closed and not self._defer_launch_event(self._on_recovery_progress, event):
            self._recovery.receive(event, self.controller.state)

    def _state_changed(self, state):
        self._recovery.sync_state(state)
        super()._state_changed(state)

    def reset(self):
        self._recovery.clear()
        super().reset()

    def close(self):
        self._recovery.close()
        super().close()

    def requires_driver_mapping(self):
        return self.workspace.coordinator.measurement_session.amplifier_driver_mode()

    def input_checks(self):
        return self._calibration_adapter.input_checks(
            driver_row_when_unused=DRIVER_UNUSED_DETAIL
        )

    def diagram(self, *, view_only=False):
        return "amplifier_test" if self.requires_driver_mapping() else "amplifier_test_no_driver"

    def load(self):
        if self.requires_driver_mapping():
            self.workspace.open_calibration_choices()
        else:
            self.workspace.choose_result("amplifier_cable_loss")

    def set_archived_target_bands(self, result):
        self._target_bands = {
            Frequency.from_document_key(row.frequency_ghz).ghz:
                compression_target_bands(row.small_signal_gain_db, row.compression_type)
            for row in result.frequencies
        }

    def _store_live_target_bands(self, data):
        bands = compression_target_bands(data.get("small_signal_gain_db", data.get("small_signal_gain")),
                                         data.get("compression_type"))
        if bands:
            self._target_bands[normalize_frequency(data["frequency"])] = bands

    def result_columns(self):
        return (("input_power_dut", "输入功率", "dBm"), ("output_power_dut", "输出功率", "dBm"),
                ("gain", "增益", "dB"), ("efficiency", "效率", "%"), ("dc_power", "DC功耗", "W"))
