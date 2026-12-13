"""独立的驱动映射测量页面。"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Callable

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .measurement_start_facade import (
    MeasurementStartFacade,
    StartMeasurementRequest,
    is_busy,
)
from application.dto import DriverPowerMappingMeasurementResult
from .archival_page import ArchivalPageMixin
from .calibration_selection import CABLE_LOSS_KEY, CalibrationSelection
from .measurement_console import MeasurementRunConsole
from .measurement_console_model import (
    archive_check,
    run_session_check,
    wiring_check,
)
from .measurement_page_session import MeasurementPageSession
from .measurement_controls import (
    MeasurementAction,
    MeasurementControlPresenter,
    state_is_active,
)
from .measurement_readout import MeasurementReadout, ReadoutMetric
from .measurement_state import (
    DriverMappingPageResultState,
    MeasurementKind,
    MeasurementStatus,
    StageResultSelection,
)
from .measurement_surface import (
    CONTROL_SURFACE,
    RESULT_SURFACE,
    build_surface,
)
from .controller_binding import PageControllerBindingMixin
from .realtime_buffer import RealtimeMeasurementBuffer
from .realtime_page import RealtimePageMixin, format_latest_number
from .plot_figure import DRIVER_MAPPING_PANELS
from .stage_summary import (
    StageSummary,
    frequency_headline,
)
from .status_panel import StatusSlot
from .theme import (
    MEASUREMENT_LEFT_PANEL_WIDTH,
    set_button_variant,
)
from .quick.measurement_controls import QuickMeasurementControls


@dataclass
class _WiringConfirm:
    """一次启动接线确认的会话令牌与对话框；返回结果只交回共享会话裁决。"""

    token: Any
    dialog: QDialog | None = None


class DriverMappingPage(
    RealtimePageMixin, ArchivalPageMixin, PageControllerBindingMixin, QWidget
):
    """驱动映射输入、接线确认、进度和结构化结果展示。"""

    # 页面只发出“用户想加载线损结果”的意图；打开文件选择器和应用层校验都由窗口
    # 负责，页面不持有路径服务，也不读取 JSON。
    load_cable_loss_requested = Signal()

    #: 页面已显示的数据变化（新频点、清空）时发出；工作台据此刷新阶段摘要。
    stage_summary_changed = Signal(object)

    def __init__(
        self,
        *,
        config_path_provider: Callable[[], str],
        run_provider: Callable[[], Any],
        connection_dialog_factory: Callable[[str, QWidget], Any],
        plot_widget_factory: Callable[[QWidget], QWidget],
        realtime_data_callback: Callable[[Mapping[str, Any]], Any] | None = None,
        clear_realtime_callback: Callable[[], Any] | None = None,
        log_callback: Callable[[str], Any] | None = None,
        error_callback: Callable[[str], Any] | None = None,
        archival_location_provider: Callable[[str, str | None], str | None] | None = None,
        archival_run_id_provider: Callable[[], str | None] | None = None,
    ) -> None:
        PageControllerBindingMixin.__init__(self)
        QWidget.__init__(self)
        self._run_provider = run_provider
        # 用户在本次会话里显式选择的线损结果；页面切换不清除，只有重新选择才替换。
        self._calibration = CalibrationSelection()
        self._start_facade = MeasurementStartFacade(
            config_path_provider=config_path_provider,
        )
        self._connection_dialog_factory = connection_dialog_factory
        self._plot_widget_factory = plot_widget_factory
        # 启动确认、提交与停止编排由双端共享的页面会话唯一持有；页面只弹窗与绑定。
        self._page_session = MeasurementPageSession(MeasurementKind.DRIVER_MAPPING)
        self._wiring: _WiringConfirm | None = None
        self._submitting = False
        self._realtime_data_callback = realtime_data_callback or (lambda _data: None)
        self._clear_realtime_callback = clear_realtime_callback or (lambda: None)
        self._log_callback = log_callback or (lambda _message: None)
        self._error_callback = error_callback or self._show_error
        self._setup_archival(
            MeasurementKind.DRIVER_MAPPING,
            location_provider=archival_location_provider,
            run_id_provider=archival_run_id_provider,
            run_provider=run_provider,
        )
        self.realtime_buffer = RealtimeMeasurementBuffer()
        self.root = self.build_ui()

    def build_ui(self) -> QWidget:
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(12)

        # 左侧窄栏自上而下放运行控制台、控制面与运行状态；右侧整块留给四张图。
        # 接线说明只保留连接图入口：测试者已知道仪器怎么接，按钮只用于防止忘记。
        # 宽度与另三个左栏页面共用 theme 里的同一个固定值。
        left_panel = QWidget()
        left_panel.setFixedWidth(MEASUREMENT_LEFT_PANEL_WIDTH)
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(12)

        control_surface = build_surface(CONTROL_SURFACE, title="测量控制")
        control_layout = control_surface.layout()
        # 一个“加载数据”入口：本页只有线损一种数据，点击直接进入文件选择器；
        # 已选来源放在按钮 tooltip 里，控制面不再是“按钮 + 来源文字”的纵向堆叠。
        self.quick_controls = QuickMeasurementControls(control_surface)
        self.quick_controls.adapter.action_requested.connect(self._on_control_action)
        self.driver_mapping_btn = self.quick_controls.action_button("startMeasurement")
        self.driver_stop_btn = self.quick_controls.action_button("stopMeasurement")
        self.show_driver_diagram_btn = self.quick_controls.action_button("viewConnectionDiagram")
        self.load_data_btn = self.quick_controls.action_button("loadMeasurementData")
        self.controls = MeasurementControlPresenter(
            MeasurementKind.DRIVER_MAPPING,
            (MeasurementAction.START, MeasurementAction.STOP),
        )
        control_layout.addWidget(self.quick_controls)
        # 运行控制台放在左栏顶部：运行时间、线损输入是否已选、接线与归档位置。
        self.console = MeasurementRunConsole()
        left_layout.addWidget(self.console)
        left_layout.addWidget(control_surface)
        self._sync_load_tooltip()
        self._refresh_console()
        self.archival_banner = self._build_archival_banner()
        left_layout.addWidget(self.archival_banner)
        # 运行状态由窗口挂进这块容器，固定一行。
        self.status_slot = StatusSlot()
        left_layout.addWidget(self.status_slot, 1)
        self.control_panel = left_panel
        layout.addWidget(left_panel)

        # 结果面只承载“测量结果”这一块内容：读数条在上，频点浏览与四张图由绘图控件自带。
        result_surface = build_surface(RESULT_SURFACE, title="测量结果")
        result_layout = result_surface.layout()
        self.readout = MeasurementReadout(result_surface)
        result_layout.addWidget(self.readout)
        self.driver_plot_widget = self._plot_widget_factory(result_surface)
        self._realtime_plot_widget = self.driver_plot_widget
        # 驱动映射只测输入-输出功率与增益；效率与 DC 功耗没有测量数据，不画空图。
        set_panels = getattr(self.driver_plot_widget, "set_panels", None)
        if set_panels is not None:
            set_panels(DRIVER_MAPPING_PANELS)
        prev_clicked = getattr(self.driver_plot_widget, "prev_clicked", None)
        next_clicked = getattr(self.driver_plot_widget, "next_clicked", None)
        if prev_clicked is not None:
            prev_clicked.connect(self.previous_frequency)
        if next_clicked is not None:
            next_clicked.connect(self.next_frequency)
        # 胶片条点击是“切到已测频点”，不是开始/停止测量；只有真实绘图控件提供
        # 这个信号时接线，测试替身保持原样。
        frequency_selected = getattr(
            self.driver_plot_widget, "frequency_selected", None
        )
        if frequency_selected is not None:
            frequency_selected.connect(self.select_frequency)
        result_layout.addWidget(self.driver_plot_widget, 1)
        layout.addWidget(result_surface, 1)
        self.readout.set_reading("—", "", self._readout_metrics(), active=False)
        self._refresh_stage_summary()
        self._refresh_console()
        return self

    def _connect_controller_signals(self, controller: Any) -> None:
        signals = controller.signals
        self._connect_archival_signals(controller)
        self._connect_signal(signals.data_update, self.update_realtime)
        self._connect_signal(signals.result, self.show_result)
        self._connect_signal(signals.state_changed, self._on_state_changed)
        self._connect_signal(signals.error, self._on_error)
        self._connect_signal(signals.stopped, self._on_stopped)
        self._connect_signal(signals.finished, self._on_finished)
        self._refresh_controls()

    def _on_control_action(self, action):
        if action == "start": self.start_measurement()
        elif action == "stop": self.stop_measurement()
        elif action == "load": self.load_cable_loss_requested.emit()
        elif action == "diagram": self.show_connection_diagram()

    def _refresh_controls(self, state=None):
        if state is None:
            state = getattr(self.controller, "state", None)
        # 忙碌判据与共享会话一致：任何阶段的进行中测量都关闭“开始/加载”，
        # 不能只在“本页没有活动测量”时放行。
        active = bool(
            getattr(self.controller, "is_busy", getattr(state, "is_active", False))
        )
        snapshot = self._page_session.snapshot()
        idle = (
            not active
            and self._wiring is None
            and not self._submitting
            and not self._closed
        )
        availability = self.controls.availability(state)
        # 控制面文案取自共享快照：别的阶段运行时、以及本页终态之后都回到“等待测量”，
        # 与独立 QML 会话的控制面语义相同（终态事实仍由阶段条/状态面板呈现）。
        status = snapshot.status if snapshot.own_run else MeasurementStatus.IDLE
        if status.is_terminal:
            status = MeasurementStatus.IDLE
        self.quick_controls.adapter.publish(
            start=(
                idle
                and self.controller is not None
                and availability.is_enabled(MeasurementAction.START)
                and not self._start_facade.stage_start_reason(MeasurementKind.DRIVER_MAPPING)
            ),
            stop=(
                not self._closed
                and availability.is_enabled(MeasurementAction.STOP)
                and status is not MeasurementStatus.STOPPING
            ),
            load=idle,
            status=status,
            confirming=snapshot.confirmation_pending,
        )

    def start_measurement(self) -> None:
        """按下“开始”：共享会话裁决确认令牌、提交与事件暂存。

        页面只保留两项页面专属判断：忙碌时先让 facade 报告更直接的原因；线损是
        驱动映射的前置输入，没有显式选择时在页面拦下。启动输入快照在 preflight
        前一次性冻结，接线确认的 QDialog 返回统一交给
        :meth:`MeasurementPageSession.confirm_start`（身份、换运行与重新 preflight
        都由共享会话执行）。
        """
        if self._closed or self._submitting or self._wiring is not None:
            return
        controller = self.controller
        if controller is not None and not is_busy(controller):
            missing = self._calibration.prompt(
                "驱动映射", requires_driver_mapping=False
            )
            if missing is not None:
                self._error_callback(missing)
                self._log_callback("未选择线损测量结果，驱动映射未启动")
                return
        launch = self._calibration.launch_inputs(
            requires_driver_mapping=False
        )
        self._submitting = True
        try:
            checked = self._start_facade.preflight(
                lambda: StartMeasurementRequest.from_session(
                    MeasurementKind.DRIVER_MAPPING,
                    self._run_provider(),
                    **launch.request_fields(),
                ),
                controller=controller,
            )
            if not isinstance(checked, StartMeasurementRequest):
                checked.report(self._log_callback, self._error_callback)
                return
            if not self._page_session.request_start(
                controller=controller,
                run_id=self._current_run_id(),
                request=checked,
            ):
                return
            self._open_wiring(self._page_session.confirmation_token)
        finally:
            self._submitting = False
            self._refresh_controls()

    def _open_wiring(self, token: Any) -> None:
        """打开启动接线确认；对话框返回只经 ``_finish_wiring`` 进入共享确认接口。"""
        try:
            dialog = self._connection_dialog_factory("driver_mapping", self)
        except (OSError, RuntimeError, ValueError) as error:
            self._page_session.cancel_confirmation()
            self._error_callback(f"无法打开接线确认: {error}")
            return
        wiring = _WiringConfirm(token=token, dialog=dialog)
        self._wiring = wiring
        self._refresh_controls()
        if self._wiring is not wiring:
            dialog.deleteLater()
            return
        dialog.finished.connect(lambda result: self._finish_wiring(wiring, result))
        dialog.finished.connect(dialog.deleteLater)
        dialog.open()

    def invalidate_wiring(self) -> None:
        """作废旧确认并关闭对话框；换 controller、窗口关闭或观测到活动测量时调用。"""
        self._page_session.cancel_confirmation()
        wiring, self._wiring = self._wiring, None
        if wiring is not None and wiring.dialog is not None:
            wiring.dialog.reject()
        self._refresh_controls()

    def bind_controller(self, controller: Any) -> None:
        if controller is not self.controller:
            self.invalidate_wiring()
        super().bind_controller(controller)

    def close(self) -> None:
        self.invalidate_wiring()
        self._page_session.close()
        super().close()

    def _finish_wiring(self, wiring: _WiringConfirm, result: int) -> None:
        if self._wiring is not wiring:
            return
        self._wiring = None
        self._submitting = True
        try:
            self._submit_start(wiring.token, result == QDialog.Accepted)
        finally:
            self._submitting = False
            self._refresh_controls()

    def _submit_start(self, token: Any, accepted: bool) -> None:
        """把 QDialog 的返回交给共享会话；接受后才构命令并提交 controller。"""
        def revalidate() -> StartMeasurementRequest | None:
            controller = self.controller
            if self._closed or controller is None:
                return None
            launch = self._calibration.launch_inputs(
                requires_driver_mapping=False
            )
            checked = self._start_facade.preflight(
                lambda: StartMeasurementRequest.from_session(
                    MeasurementKind.DRIVER_MAPPING,
                    self._run_provider(),
                    **launch.request_fields(),
                ),
                controller=controller,
            )
            if isinstance(checked, StartMeasurementRequest):
                return checked
            checked.report(self._log_callback, self._error_callback)
            return None

        if not self._page_session.confirm_start(
            accepted,
            token=token,
            controller=self.controller,
            run_id=self._current_run_id(),
            revalidate=revalidate,
        ):
            return
        decision = self._start_facade.prepare_confirmed(
            token.request, controller=token.controller
        )
        self._log_callback("驱动映射现场接线已确认")
        started = self._page_session.commit_launch(
            decision.launch,
            replace_results=self.reset_realtime_data,
            error_feedback=(self._on_error,),
            before_replay=lambda launch: self._archival_try_start(
                launch, "驱动映射测试未能启动，未开始测量"
            ),
        )
        self._page_session.finish_submission(bool(started))

    def stop_measurement(self) -> None:
        if self.controller is not None:
            self.invalidate_wiring()
            self.controller.stop()

    def show_connection_diagram(self) -> None:
        self._connection_dialog_factory("driver_mapping", self).exec()

    def show_loaded_cable_loss(
        self,
        *,
        path: str,
        filename: str,
        created_at: str,
        sha256: str,
        size_bytes: int,
    ) -> None:
        """记录用户显式选择的线损结果，并更新“加载数据”的来源说明。

        文件内容、阶段目录边界与结果类型已由应用层校验；页面只保存窗口交回的事实，
        不读取文件，也不把这里的显示当成测量输入的第二次校验。``sha256`` 与
        ``size_bytes`` 是选择那一刻的文件事实，启动时由应用层复核文件没有被替换。
        日志只说“已选择”，不暗示正在运行（或下一次）测量已经消费了这份文件。
        """
        self._calibration = self._calibration.record(
            CABLE_LOSS_KEY,
            path=path,
            filename=filename,
            created_at=created_at,
            sha256=sha256,
            size_bytes=size_bytes,
        )
        self._sync_load_tooltip()
        self._refresh_console()
        self._log_callback(
            f"已选择驱动映射线损测量结果：{filename}"
            f"（测量时间：{created_at}）"
        )

    @property
    def cable_loss_selection(self) -> StageResultSelection | None:
        """当前显式选择的线损结果；未选择时为 ``None``。"""
        return self._calibration.cable_loss

    def _sync_load_tooltip(self) -> None:
        """把已选的线损来源写进“加载数据”的 tooltip：控制面不再常驻来源文字。"""
        button = getattr(self, "load_data_btn", None)
        if button is None:
            return
        button.setToolTip(
            self._calibration.load_tooltip(requires_driver_mapping=False)
        )

    @property
    def _realtime_data(self):
        return self.realtime_buffer.data

    @property
    def _frequency_list(self):
        return [str(value) for value in self.realtime_buffer.frequencies]

    def show_result(self, reference: Any) -> None:
        if getattr(reference, "kind", None) is not MeasurementKind.DRIVER_MAPPING:
            return
        if self._page_session.defer_launch_event(self.show_result, reference):
            return
        value = getattr(reference, "value", None)
        if isinstance(value, DriverMappingPageResultState):
            rows = value.rows
        elif isinstance(value, DriverPowerMappingMeasurementResult):
            rows = (
                {
                    "frequency": point.frequency_ghz,
                    "input_power": point.source_power_dbm,
                    "output_power": point.driver_output_power_dbm,
                    "gain": point.gain_db,
                }
                for point in value.raw_points
            )
        else:
            self._error_callback("驱动映射测量结果不是正式结果模型，无法显示")
            return
        invalid_rows = False
        self._suspend_stage_summary = True
        try:
            for row in rows:
                frequency = str(row.get("frequency", ""))
                if not frequency:
                    invalid_rows = True
                    continue
                try:
                    input_power = float(row["input_power"])
                    output_power = float(row["output_power"])
                except (KeyError, TypeError, ValueError):
                    invalid_rows = True
                    continue
                sweep = self._realtime_data.get(frequency, {}).copy()
                sweep["frequency"] = frequency
                existing = sweep.get("sweep_data", {})
                if not isinstance(existing, Mapping):
                    existing = {}
                inputs = list(existing.get("input_power_sg", ()))
                outputs = list(existing.get("output_power_driver", ()))
                gains = list(existing.get("gain", ()))
                inputs.append(input_power)
                outputs.append(output_power)
                # 正式结果的增益已经由 DTO 校验为“输出功率 - 源功率”；旧的
                # 页面行数据没有 gain 字段时也在这里补算，保持历史结果显示兼容。
                try:
                    gain = float(row.get("gain", output_power - input_power))
                except (TypeError, ValueError):
                    invalid_rows = True
                    continue
                if not math.isfinite(gain):
                    invalid_rows = True
                    continue
                gains.append(gain)
                sweep["sweep_data"] = {
                    "input_power_sg": inputs,
                    "output_power_driver": outputs,
                    "gain": gains,
                }
                self.update_realtime(sweep)
        finally:
            self._suspend_stage_summary = False
            self._refresh_stage_summary()
        if invalid_rows:
            self._error_callback("驱动映射结果包含无效功率点，已跳过无效数据")

    def stage_summary(self) -> StageSummary:
        """从已显示的实时缓存里取摘要；不读结果 DTO，也不发起新的测量查询。"""
        frequencies = self.realtime_buffer.frequencies
        if not frequencies:
            return StageSummary.not_started()
        return StageSummary(frequency_headline(len(frequencies)))

    def _update_plot(self, data: Mapping[str, Any]) -> None:
        update_plot = getattr(self.driver_plot_widget, "update_plot", None)
        if update_plot is not None:
            update_plot(dict(data))

    def _measurement_active(self) -> bool:
        controller = getattr(self, "controller", None)
        if controller is None:
            return False
        return state_is_active(getattr(controller, "state", None))

    def _accept_realtime_data(self) -> bool:
        """共享 controller 会广播所有阶段；驱动映射页只消费自己的数据。"""
        controller = getattr(self, "controller", None)
        kind = getattr(getattr(controller, "state", None), "kind", None)
        return kind is None or kind is MeasurementKind.DRIVER_MAPPING

    def _readout_metrics(
        self, data: Mapping[str, Any] | None = None
    ) -> tuple[ReadoutMetric, ...]:
        """驱动映射读数：输入/输出功率与两处点数，不推算增益或效率。"""
        if data is None:
            return (
                ReadoutMetric("输入功率", "—", "dBm"),
                ReadoutMetric("输出功率", "—", "dBm"),
                ReadoutMetric("扫频点", "—", "点"),
                ReadoutMetric("已测频点", "—", "个"),
            )
        sweep = data.get("sweep_data", {})
        if not isinstance(sweep, Mapping):
            sweep = {}
        inputs = sweep.get("input_power_sg", ())
        outputs = sweep.get("output_power_driver", ())
        points = max(
            len(inputs) if isinstance(inputs, (list, tuple)) else 0,
            len(outputs) if isinstance(outputs, (list, tuple)) else 0,
        )
        return (
            ReadoutMetric(
                "输入功率", format_latest_number(inputs, 1), "dBm"
            ),
            ReadoutMetric(
                "输出功率", format_latest_number(outputs, 1), "dBm"
            ),
            ReadoutMetric("扫频点", str(points) if points else "—", "点"),
            ReadoutMetric(
                "已测频点",
                str(len(self.realtime_buffer.frequencies)) or "—",
                "个",
            ),
        )

    def _update_readout(
        self, data: Mapping[str, Any], *, animate: bool = False
    ) -> None:
        readout = getattr(self, "readout", None)
        if readout is None:
            return
        frequency = str(data.get("frequency", "")).strip()
        readout.set_reading(
            frequency or "—",
            "GHz" if frequency else "",
            self._readout_metrics(data),
            active=self._measurement_active(),
            animate=animate,
        )

    def _reset_readout(self) -> None:
        readout = getattr(self, "readout", None)
        if readout is not None:
            readout.set_reading(
                "—",
                "",
                self._readout_metrics(),
                active=self._measurement_active(),
                animate=False,
            )

    def update_realtime(self, data: Any) -> None:
        """实时数据入口：启动提交未返回时先暂存，由共享会话按原顺序重放一次。"""
        if self._page_session.defer_launch_event(self.update_realtime, data):
            return
        super().update_realtime(data)

    def _on_state_changed(self, state: Any) -> None:
        self._page_session.observe(state)
        if self._wiring is not None and state_is_active(state):
            self.invalidate_wiring()
        self.controls.apply(state)
        self._refresh_controls(state)
        readout = getattr(self, "readout", None)
        if readout is not None:
            readout.set_active(self._measurement_active())
        self._refresh_console()

    def on_activated(self) -> None:
        """回到本页时刷新运行事实：运行可能已重新连接，线损选择也可能已变化。"""
        super().on_activated()
        token = self._page_session.confirmation_token
        if (
            self._archival_run_id_provider is not None
            and token is not None
            and self._current_run_id() != token.run_id
        ):
            self.invalidate_wiring()
        self._sync_load_tooltip()
        self._refresh_console()

    def _refresh_console(self) -> None:
        """把运行时间、线损选择与归档位置写进左栏控制台。"""
        console = getattr(self, "console", None)
        if console is None:
            return
        run_id = self._current_run_id()
        configured = self._archival_location_provider is not None
        directory = self._archival_directory(run_id)
        console.set_run_facts(
            run_id=run_id,
            archive=directory,
            archive_configured=configured,
        )
        console.set_checks(
            (
                run_session_check(run_id),
                *self._calibration.input_checks(
                    requires_driver_mapping=False
                ),
                wiring_check(),
                archive_check(directory, configured=configured),
            )
        )

    def set_animations_enabled(self, enabled: bool) -> None:
        """外壳关闭动效时，读数条的数值淡入与呼吸点一起落到静态外观。"""
        self.readout.set_animations_enabled(enabled)

    def _on_error(self, message: str) -> None:
        if self._page_session.defer_launch_event(self._on_error, message):
            return
        if not self._archival_is_for_this_page():
            return
        self._publish_idle_controls()
        if getattr(self, "readout", None) is not None:
            self.readout.set_active(False)
        self._archival_test_failed(message)
        self._error_callback(message)

    def _on_stopped(self, reason: str) -> None:
        if self._page_session.defer_launch_event(self._on_stopped, reason):
            return
        if not self._archival_is_for_this_page():
            return
        self._publish_idle_controls()
        if getattr(self, "readout", None) is not None:
            self.readout.set_active(False)
        self._archival_test_stopped(reason, self._partial_result_path())

    def _on_finished(self) -> None:
        if self._page_session.defer_launch_event(self._on_finished):
            return
        if not self._archival_is_for_this_page():
            return
        self._publish_idle_controls()
        if getattr(self, "readout", None) is not None:
            self.readout.set_active(False)
        self._archival_test_finished()

    def _on_archival_progress(self, value: Any) -> None:
        if self._page_session.defer_launch_event(self._on_archival_progress, value):
            return
        super()._on_archival_progress(value)

    def show_archival(self, outcome: Any) -> None:
        if self._page_session.defer_launch_event(self.show_archival, outcome):
            return
        super().show_archival(outcome)

    def _publish_idle_controls(self):
        self.controls.show_idle()
        self.quick_controls.adapter.publish(
            start=not self._closed, stop=False, load=not self._closed,
            status=MeasurementStatus.IDLE,
            confirming=self._page_session.snapshot().confirmation_pending,
        )

    def _show_error(self, message: str) -> None:
        QMessageBox.critical(self, "错误", message)


__all__ = ["DriverMappingPage"]
