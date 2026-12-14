"""独立的主功放测量页面。"""

from __future__ import annotations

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

from .archival_page import ArchivalPageMixin
from .calibration_selection import (
    CABLE_LOSS_KEY,
    DRIVER_MAPPING_KEY,
    DRIVER_UNUSED_DETAIL,
    CalibrationSelection,
)
from .load_data_dialog import choose_load_target
from .load_target_model import LoadTarget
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
from .measurement_start_facade import (
    MeasurementStartFacade,
    StartMeasurementRequest,
    is_busy,
)
from .measurement_state import MeasurementKind, MeasurementStatus, StageResultSelection
from .measurement_surface import CONTROL_SURFACE, RESULT_SURFACE, build_surface
from .controller_binding import PageControllerBindingMixin
from .realtime_buffer import AmplifierResults
from .realtime_page import RealtimePageMixin, format_latest_number
from .recovery_progress import RecoveryProgressWindow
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
from .quick.measurement_session_adapter import QuickMeasurementSessionAdapter


@dataclass
class _WiringConfirm:
    """一次启动接线确认的会话令牌与对话框；返回结果只交回共享会话裁决。"""

    token: Any
    dialog: QDialog | None = None


class AmplifierPage(
    RealtimePageMixin, ArchivalPageMixin, PageControllerBindingMixin, QWidget
):
    """主功放测量的输入、接线确认、进度和实时曲线展示。"""

    # 页面只发出“用户想加载某类校准输入”的意图；打开文件选择器和应用层校验都由
    # 窗口负责，页面不持有路径服务，也不读取 JSON。
    load_cable_loss_requested = Signal()
    load_driver_mapping_requested = Signal()

    #: 页面已显示的数据变化（新频点、清空）时发出；工作台据此刷新阶段摘要。
    stage_summary_changed = Signal(object)

    def __init__(
        self,
        *,
        config_path_provider: Callable[[], str],
        run_provider: Callable[[], Any],
        driver_mode_provider: Callable[[], bool],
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
        # 用户在本次会话里显式选择的校准输入；页面切换不清除，只有重新选择才替换。
        # 两个来源互不关联：可以来自不同日期、不同运行，兼容性由应用层校验。
        self._calibration = CalibrationSelection()
        self._start_facade = MeasurementStartFacade(
            config_path_provider=config_path_provider,
        )
        # 启动确认、提交与停止编排由双端共享的页面会话唯一持有；页面只弹窗与绑定。
        self._page_session = MeasurementPageSession(MeasurementKind.AMPLIFIER)
        # 控制面由共享适配器合成；本页只提供 controller 忙碌与状态文案投影。
        self._session_adapter = QuickMeasurementSessionAdapter(self._page_session)
        self._wiring: _WiringConfirm | None = None
        self._submitting = False
        self._driver_mode_provider = driver_mode_provider
        self._connection_dialog_factory = connection_dialog_factory
        self._plot_widget_factory = plot_widget_factory
        self._realtime_data_callback = realtime_data_callback or (lambda _data: None)
        self._clear_realtime_callback = clear_realtime_callback or (lambda: None)
        self._log_callback = log_callback or (lambda _message: None)
        self._error_callback = error_callback or self._show_error
        self._setup_archival(
            MeasurementKind.AMPLIFIER,
            location_provider=archival_location_provider,
            run_id_provider=archival_run_id_provider,
            run_provider=run_provider,
        )
        # 频点缓存、目标带、浏览与清理由共享主功放结果唯一持有；本页只把快照画到
        # 读数条与绘图控件，并在终止事件里交出最后一帧（ArchivalPageMixin 钩子）。
        self.realtime_buffer = AmplifierResults()
        self._recovery = RecoveryProgressWindow(
            self, parent_window=lambda: self.window().windowHandle(),
            request_stop=self.stop_measurement,
            run_id_provider=lambda: self.controller.active_run_id if self.controller else None,
        )
        self.root = self.build_ui()

    def build_ui(self) -> QWidget:
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(12)

        # 左侧窄栏自上而下放运行控制台、控制面与运行状态；右侧整块留给结果面。
        # 测量结果由频点浏览图按频点展示，页面不再重复列一份结果表。
        # 接线说明只保留连接图入口：测试者已知道仪器怎么接，按钮只用于防止忘记。
        # 宽度与另三个左栏页面共用 theme 里的同一个固定值。
        left_panel = QWidget()
        left_panel.setFixedWidth(MEASUREMENT_LEFT_PANEL_WIDTH)
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(12)

        control_surface = build_surface(CONTROL_SURFACE, title="测量控制")
        control_layout = control_surface.layout()
        # 一个“加载数据”入口：主功放要用的线损与驱动映射都在点击后的对话框里选，
        # 左栏因此与另两个测量页保持同一种两行动作布局。
        self.quick_controls = QuickMeasurementControls(control_surface)
        self.quick_controls.adapter.action_requested.connect(self._on_control_action)
        self.amplifier_test_btn = self.quick_controls.action_button("startMeasurement")
        self.stop_btn = self.quick_controls.action_button("stopMeasurement")
        self.show_amp_diagram_btn = self.quick_controls.action_button("viewConnectionDiagram")
        self.load_data_btn = self.quick_controls.action_button("loadMeasurementData")
        self.controls = MeasurementControlPresenter(
            MeasurementKind.AMPLIFIER,
            (MeasurementAction.START, MeasurementAction.STOP),
        )
        control_layout.addWidget(self.quick_controls)
        # 运行控制台放在左栏顶部：运行时间、两类校准输入、接线与归档位置。
        self.console = MeasurementRunConsole()
        left_layout.addWidget(self.console)
        left_layout.addWidget(control_surface)
        self._sync_driver_input_availability()
        self._refresh_console()
        self.archival_banner = self._build_archival_banner()
        left_layout.addWidget(self.archival_banner)
        # 运行状态由窗口挂进这块容器，固定一行。
        self.status_slot = StatusSlot()
        left_layout.addWidget(self.status_slot, 1)
        self.control_panel = left_panel
        layout.addWidget(left_panel)

        # 结果面统一包住绘图控件：读数条在上，频点浏览仍由绘图控件自带。
        result_surface = build_surface(RESULT_SURFACE, title="测量结果")
        result_layout = result_surface.layout()
        self.readout = MeasurementReadout(result_surface)
        result_layout.addWidget(self.readout)
        self.amplifier_plot_widget = self._plot_widget_factory(result_surface)
        self._realtime_plot_widget = self.amplifier_plot_widget
        for signal_name, slot in (("prev_clicked", self.previous_frequency), ("next_clicked", self.next_frequency)):
            signal = getattr(self.amplifier_plot_widget, signal_name, None)
            if signal is not None:
                signal.connect(slot)
        # 胶片条点击切换到已测频点；页面只改浏览位置，不触发测量命令。
        frequency_selected = getattr(
            self.amplifier_plot_widget, "frequency_selected", None
        )
        if frequency_selected is not None:
            frequency_selected.connect(self.select_frequency)
        result_layout.addWidget(self.amplifier_plot_widget, 1)
        layout.addWidget(result_surface, 1)
        self.readout.set_reading("—", "", self._readout_metrics(), active=False)
        self._refresh_stage_summary()
        self._refresh_controls()
        return self

    def _connect_controller_signals(self, controller: Any) -> None:
        signals = controller.signals
        self._recovery.clear()
        recovery = getattr(signals, "recovery_progress", None)
        if recovery is not None:
            self._connect_signal(recovery, self._on_recovery_progress)
        self._connect_archival_signals(controller)
        self._connect_signal(signals.data_update, self.update_realtime)
        self._connect_signal(signals.state_changed, self._on_state_changed)
        self._connect_signal(signals.error, self._on_error)
        self._connect_signal(signals.stopped, self._on_stopped)
        self._connect_signal(signals.finished, self._on_finished)
        if hasattr(signals, "thread_finished"):
            self._connect_signal(signals.thread_finished, self._refresh_controls)
        self._refresh_controls()

    def _on_control_action(self, action):
        if action == "start": self.start_measurement()
        elif action == "stop": self.stop_measurement()
        elif action == "load": self._on_load_data_clicked()
        elif action == "diagram": self.show_connection_diagram()

    def _refresh_controls(self, state=None):
        if state is None:
            state = getattr(self.controller, "state", None)
        # 忙碌判据与共享会话一致：业务已到终态但 worker 尚未收完线程时，端口仍不能
        # 交接，开始/加载必须继续关闭；共享适配器负责把这条事实合成为控制面。
        busy = bool(
            getattr(self.controller, "is_busy", getattr(state, "is_active", False))
        )
        snapshot = self._page_session.snapshot()
        availability = self.controls.availability(state)
        # 控制面文案取自共享快照：别的阶段运行时、以及本页终态之后都回到“等待测量”，
        # 与独立 QML 会话的控制面语义相同（终态事实仍由阶段条/状态面板呈现）。
        status = snapshot.status if snapshot.own_run else MeasurementStatus.IDLE
        if status.is_terminal:
            status = MeasurementStatus.IDLE
        self.quick_controls.adapter.publish(**self._session_adapter.controls(
            start_enabled=(
                self.controller is not None
                and availability.is_enabled(MeasurementAction.START)
            ),
            stop_enabled=availability.is_enabled(MeasurementAction.STOP),
            ready=self.controller is not None,
            stage_blocked=bool(
                self._start_facade.stage_start_reason(MeasurementKind.AMPLIFIER)
            ),
            busy=busy,
            status=status,
        ))

    def start_measurement(self) -> None:
        """按下“开始”：共享会话裁决确认令牌、提交与事件暂存。

        页面只保留两项页面专属判断：忙碌时先让 facade 报告更直接的原因；校准输入
        （驱动模式）是主功放测量的前置条件，没有显式选择时在页面拦下。启动输入快照
        在 preflight 前一次性冻结，接线确认的 QDialog 返回统一交给
        :meth:`MeasurementPageSession.confirm_start`（身份、换运行与重新 preflight
        都由共享会话执行）。
        """
        if self._closed or self._submitting or self._wiring is not None:
            return
        controller = self.controller
        # 校准输入是主功放测量的前置条件：驱动关闭只要求线损，驱动开启要求线损
        # 和驱动映射。这里在每次点击时按当前驱动模式重新判定，配置在页面外被修改
        # 后不会沿用上一次的结论；未选择时直接拦下，不打开接线确认、不提交
        # controller，因此不会启动仪器连接。页面只判断“是否选过”，文件内容与
        # 兼容性仍由应用层在测量开始前校验。
        #
        # 其它页面测量运行时先让 facade 统一报告“已有测量正在运行”，不要用
        # 输入缺失掩盖更直接的原因；忙碌判据来自 facade 的 is_busy。
        if controller is not None and not is_busy(controller):
            self._sync_driver_input_availability()
            missing = self._calibration.prompt(
                "主功放", requires_driver_mapping=bool(self._driver_mode_provider())
            )
            if missing is not None:
                self._error_callback(missing)
                self._log_callback("未选择主功放必需的校准输入，主功放测试未启动")
                return
        # controller 只在 preflight 时读取一次：决策携带检查过的那个对象，接线确认
        # 的异步返回后不会重新读取 self.controller。启动输入快照同时冻结，本次运行
        # 不会因为运行中改动选择而换输入。
        launch = self._calibration.launch_inputs(
            requires_driver_mapping=bool(self._driver_mode_provider())
        )
        self._submitting = True
        try:
            checked = self._start_facade.preflight(
                lambda: StartMeasurementRequest.from_session(
                    MeasurementKind.AMPLIFIER,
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

    def _wiring_diagram_type(self) -> str:
        """按驱动模式选择连接图；接线确认与查看连接图共用同一结论。"""
        return (
            "amplifier_test"
            if self._driver_mode_provider()
            else "amplifier_test_no_driver"
        )

    def _open_wiring(self, token: Any) -> None:
        """打开启动接线确认；对话框返回只经 ``_finish_wiring`` 进入共享确认接口。"""
        try:
            dialog = self._connection_dialog_factory(
                self._wiring_diagram_type(), self
            )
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
                requires_driver_mapping=bool(self._driver_mode_provider())
            )
            checked = self._start_facade.preflight(
                lambda: StartMeasurementRequest.from_session(
                    MeasurementKind.AMPLIFIER,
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
        self._log_callback("主功放现场接线已确认")
        started = self._page_session.commit_launch(
            decision.launch,
            replace_results=self.reset_realtime_data,
            error_feedback=(self._on_error,),
            before_replay=lambda launch: self._archival_try_start(
                launch, "主功放测试未能启动，未开始测量"
            ),
        )
        self._page_session.finish_submission(bool(started))

    def on_activated(self) -> None:
        """配置可能在别的页面被修改：回到本页时重新同步加载数据入口。"""
        super().on_activated()
        token = self._page_session.confirmation_token
        if (
            self._archival_run_id_provider is not None
            and token is not None
            and self._current_run_id() != token.run_id
        ):
            self.invalidate_wiring()
        self._sync_driver_input_availability()

    def close(self) -> None:
        self.invalidate_wiring()
        self._page_session.close()
        self._recovery.close()
        super().close()

    def stop_measurement(self) -> None:
        if self.controller is not None:
            self.invalidate_wiring()
            self.controller.stop()

    def show_connection_diagram(self) -> None:
        self._connection_dialog_factory(self._wiring_diagram_type(), self).exec()

    def _load_targets(self) -> tuple[LoadTarget, ...]:
        """当前驱动模式下可加载的校准数据。

        无驱放模式只有线损一项；这时“加载数据”与另两个单来源页面一样直接打开
        文件选择器，不弹只剩一个选项的对话框。驱动映射的旧选择保留，但不作为
        本模式的加载目标。
        """
        return self._calibration.load_targets(
            requires_driver_mapping=bool(self._driver_mode_provider())
        )

    def _on_load_data_clicked(self) -> None:
        """唯一的加载入口：两类数据选择其一，只有一项时直接进入文件选择。"""
        targets = self._load_targets()
        if not targets:
            return
        key = (
            targets[0].key
            if len(targets) == 1
            else choose_load_target(self, targets)
        )
        if key is not None:
            self._request_stage_result(key)

    def _request_stage_result(self, key: str) -> None:
        """把“想加载哪一类”的意图交给窗口；页面不打开文件选择器。"""
        if key == CABLE_LOSS_KEY:
            self.load_cable_loss_requested.emit()
        elif key == DRIVER_MAPPING_KEY:
            self.load_driver_mapping_requested.emit()
        else:
            raise ValueError(f"未知的加载数据类型: {key!r}")

    def _sync_load_tooltip(self) -> None:
        """把已选的两份来源写进“加载数据”的 tooltip：常驻文字不进左栏。"""
        button = getattr(self, "load_data_btn", None)
        if button is not None:
            button.setToolTip(
                self._calibration.load_tooltip(
                    requires_driver_mapping=bool(self._driver_mode_provider())
                )
            )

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
            f"已选择主功放线损测量结果：{filename}"
            f"（测量时间：{created_at}）"
        )

    def show_loaded_driver_mapping(
        self,
        *,
        path: str,
        filename: str,
        created_at: str,
        sha256: str,
        size_bytes: int,
    ) -> None:
        """记录用户显式选择的驱动映射结果；与线损选择互不覆盖。"""
        self._calibration = self._calibration.record(
            DRIVER_MAPPING_KEY,
            path=path,
            filename=filename,
            created_at=created_at,
            sha256=sha256,
            size_bytes=size_bytes,
        )
        self._sync_driver_input_availability()
        self._log_callback(
            f"已选择主功放驱动映射测量结果：{filename}"
            f"（测量时间：{created_at}）"
        )

    @property
    def cable_loss_selection(self) -> StageResultSelection | None:
        """当前显式选择的线损结果；未选择时为 ``None``。"""
        return self._calibration.cable_loss

    @property
    def driver_mapping_selection(self) -> StageResultSelection | None:
        """当前显式选择的驱动映射结果；未选择时为 ``None``。"""
        return self._calibration.driver_mapping

    def _sync_driver_input_availability(self) -> None:
        """驱动关闭时“加载数据”里不再出现驱放一项，已选映射保留但不参与检查。"""
        self._sync_load_tooltip()
        self._refresh_console()

    def _refresh_console(self) -> None:
        """把运行时间、校准输入与归档位置写进左栏控制台。"""
        console = getattr(self, "console", None)
        if console is None:
            return
        driver_mode = bool(self._driver_mode_provider())
        run_id = self._current_run_id()
        configured = self._archival_location_provider is not None
        directory = self._archival_directory(run_id)
        console.set_run_facts(
            run_id=run_id,
            archive=directory,
            archive_configured=configured,
        )
        checks = [
            run_session_check(run_id),
            *self._calibration.input_checks(
                requires_driver_mapping=driver_mode,
                driver_row_when_unused=DRIVER_UNUSED_DETAIL,
            ),
        ]
        checks.append(wiring_check())
        checks.append(archive_check(directory, configured=configured))
        console.set_checks(tuple(checks))

    def stage_summary(self) -> StageSummary:
        """从已显示的实时缓存里取摘要；不读结果 DTO，也不发起新的测量查询。"""
        frequencies = self.realtime_buffer.frequencies
        if not frequencies:
            return StageSummary.not_started()
        return StageSummary(frequency_headline(len(frequencies)))

    def _update_plot(self, data: Mapping[str, Any]) -> None:
        update_plot = getattr(self.amplifier_plot_widget, "update_plot", None)
        if update_plot is not None:
            update_plot(dict(data))

    def update_realtime(self, data: Any) -> None:
        """实时数据入口：启动提交未返回时先暂存，由共享会话按原顺序重放一次。"""
        if self._page_session.defer_launch_event(self.update_realtime, data):
            return
        super().update_realtime(data)

    def _measurement_active(self) -> bool:
        controller = getattr(self, "controller", None)
        if controller is None:
            return False
        return state_is_active(getattr(controller, "state", None))

    def _accept_realtime_data(self) -> bool:
        """共享 controller 会广播所有阶段；主功放页只消费自己的数据。"""
        controller = getattr(self, "controller", None)
        kind = getattr(getattr(controller, "state", None), "kind", None)
        return kind is None or kind is MeasurementKind.AMPLIFIER

    def _readout_metrics(
        self, data: Mapping[str, Any] | None = None
    ) -> tuple[ReadoutMetric, ...]:
        """主功放读数：输出功率、增益、效率与 DC 功耗，全部取扫频的最后一点。"""
        if data is None:
            return (
                ReadoutMetric("输出功率", "—", "dBm"),
                ReadoutMetric("增益", "—", "dB"),
                ReadoutMetric("效率", "—", "%"),
                ReadoutMetric("DC功耗", "—", "W"),
            )
        sweep = data.get("sweep_data", {})
        if not isinstance(sweep, Mapping):
            sweep = {}
        output = sweep.get("output_power_dut", sweep.get("output_power_driver"))
        return (
            ReadoutMetric("输出功率", format_latest_number(output, 1), "dBm"),
            ReadoutMetric("增益", format_latest_number(sweep.get("gain"), 1), "dB"),
            ReadoutMetric(
                "效率", format_latest_number(sweep.get("efficiency"), 1), "%"
            ),
            ReadoutMetric(
                "DC功耗", format_latest_number(sweep.get("dc_power"), 2), "W"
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

    def _on_state_changed(self, state: Any) -> None:
        self._page_session.observe(state)
        if self._wiring is not None and state_is_active(state):
            self.invalidate_wiring()
        self._recovery.sync_state(state)
        self.controls.apply(state)
        self._refresh_controls(state)
        readout = getattr(self, "readout", None)
        if readout is not None:
            readout.set_active(self._measurement_active())
        self._refresh_console()

    def _on_recovery_progress(self, event) -> None:
        # 恢复事件入口只有两处：共享会话先裁决启动暂存/所属阶段，恢复窗口再按当前
        # 运行身份过滤并打开进度窗。
        if self._closed:
            return
        if self._page_session.defer_launch_event(self._on_recovery_progress, event):
            return
        if self.controller is None:
            return
        self._recovery.receive(event, self.controller.state)

    def _on_archival_progress(self, value: Any) -> None:
        if self._page_session.defer_launch_event(self._on_archival_progress, value):
            return
        super()._on_archival_progress(value)

    def show_archival(self, outcome: Any) -> None:
        if self._page_session.defer_launch_event(self.show_archival, outcome):
            return
        super().show_archival(outcome)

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

    def _finalize_pending_results(self) -> None:
        """终止事件前把共享主功放结果标记为已发布：本页数据到达即同步绘制。"""
        self.realtime_buffer.flush()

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
        # 测试确实完成了，但没有收到归档结果时如实提示状态未知。
        self._archival_test_finished()

    def _publish_idle_controls(self):
        self.controls.show_idle()
        # 终态事件之后仍可能有 worker 收尾窗口：共享适配器按 controller.is_busy
        # 关闭开始/加载，直到 thread_finished 刷新后才恢复。
        self._refresh_controls()

    def _show_error(self, message: str) -> None:
        QMessageBox.critical(self, "错误", message)


__all__ = ["AmplifierPage"]
