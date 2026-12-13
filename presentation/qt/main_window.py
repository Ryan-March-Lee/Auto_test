"""主窗口：Qt 窗口组装、页面注册和信号连接。

配置读写、命名配置快照、执行上下文与仪器端口生命周期由
:class:`presentation.qt.application_coordinator.ApplicationCoordinator` 持有；
窗口只负责把用户意图转发给协调器、连接 Qt 信号并把结果展示给用户。命名配置的
弹窗与提示集中在 :mod:`presentation.qt.configuration_snapshot_actions`。
"""

import logging
import sys
from typing import Any

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QApplication, QLabel, QMainWindow, QMessageBox,
    QStackedWidget, QTabWidget, QVBoxLayout, QWidget,
)

from app.qt_composition import (
    build_coordinator_kwargs,
    build_device_scanner_factory,
    default_paths,
)
from infrastructure.logging.app_logging import setup_logging
from presentation.qt.application_coordinator import ApplicationCoordinator
from presentation.qt.configuration_editor import ConfigurationEditor
from presentation.qt.configuration_snapshot_actions import ConfigurationSnapshotActions
from presentation.qt.test_configuration_page import TestConfigurationPage
from presentation.qt.configuration_session import ConfigurationSession
from presentation.qt.connection_dialog import ConnectionDialog
from presentation.qt.connection_worker_binding import ConnectionWorkerBinding
from presentation.qt.instrument_setup_page import InstrumentSetupPage
from presentation.qt.power_configuration_page import PowerConfigurationPage
from presentation.qt.rack_overview_page import RackOverviewPage
from presentation.qt.run_flow_state import RunFlowState
from presentation.qt.history_view_model import HistoryViewModel
from presentation.qt.measurement_stage import MEASUREMENT_STAGES
from presentation.qt.measurement_workspace import MeasurementWorkspace
from presentation.qt.pages import PageContext, build_pages
from presentation.qt.quick.plot_widget import QuickPlotWidget
from presentation.qt.quick.stage_result_picker import StageResultPicker
from presentation.qt.quick.stage_result_binding import (
    StageResultSelectionBinding,
    dispatch_selected_result,
)
from presentation.qt.quick.workspace_status import WorkspaceStatusBadge
from presentation.qt.stage_result_loading import (
    backfill_simulated_calibration,
)
from presentation.qt.status_panel import StatusPanel
from presentation.qt.theme import apply_theme, build_stylesheet
from presentation.qt.visualization_page import VisualizationPage
from presentation.qt.welcome_page import WelcomePage, apply_test_mode
from presentation.qt.window_geometry import fit_window_to_screen
from presentation.qt.window_close import CloseActions, WindowShutdown, confirm_with_wiring
from presentation.qt.workspace_binding import WorkspaceBinding
from presentation.qt.workspace_state import mode_text

# 全局样式表来自统一主题层：颜色、字号与控件外观只在 presentation.qt.theme 定义一次。
APPLICATION_STYLE = build_stylesheet()


def apply_light_theme(app: QApplication) -> None:
    """固定界面浅色配色，不受系统深色模式影响。

    Windows 处于深色模式时，Qt 6 会给出深色调色板；而样式表只覆盖了部分控件，
    未被覆盖的容器（滚动区内容、分组框边距、QFrame 边框、布局间隙）会露出深色
    底，界面上表现为大量“黑框”。这里在安装样式表之前强制浅色配色、浅色调色板与
    基准字体，保证未单独设置样式的区域也是浅底深字。
    """
    apply_theme(app)


class MainWindow(StageResultSelectionBinding, ConfigurationSnapshotActions, QMainWindow):
    """主窗口：只组装 Qt 界面、注册页面并连接信号。"""

    def __init__(self, config_path=None, *, paths: Any | None = None,
                 quick_configuration_wizard: bool | None = None):
        super().__init__()
        # 默认保留有完整动效的前四页；显式 True/False 仍选择整套 QML/Widgets 向导。
        self._quick_wizard_views = quick_configuration_wizard is True
        self.quick_configuration_wizard = quick_configuration_wizard is not False
        self.paths = paths or default_paths()
        self.setWindowTitle("PA自动测试系统 v1.0")
        # 初始几何按屏幕可用区域计算（居中、避开任务栏）；包体尺寸见 window_geometry。
        fit_window_to_screen(self)
        self.coordinator = ApplicationCoordinator(
            **build_coordinator_kwargs(self.paths, config_path=config_path),
            log=self.add_log_message,
            warn=lambda title, message: QMessageBox.warning(self, title, message),
            error=self.on_measurement_error,
        )
        self.coordinator.add_finalization_settled_observer(self._restore_test_config_page)
        self.coordinator.add_instrument_recovery_settled_observer(self._restore_test_config_page)
        self._connection_binding = ConnectionWorkerBinding(
            self, warn=lambda title, message: QMessageBox.warning(self, title, message)
        )
        self.measurement_controller.signals.thread_finished.connect(
            self._on_measurement_controller_thread_finished
        )
        self.measurement_controller.signals.message.connect(self.add_log_message)
        self.measurement_controller.signals.rejected.connect(self.add_log_message)
        # 仿真运行的阶段结果同时回填下游页面的校准来源；正式运行里这个槽不做任何事。
        self.measurement_controller.signals.result.connect(
            self._backfill_simulated_calibration
        )
        self.coordinator.load_configuration()
        self.init_ui()
        self._shutdown_window = self._build_window_shutdown()
        self.log_timer = QTimer(self)
        self.log_timer.timeout.connect(self.update_status)
        self.log_timer.start(100)  # 100ms更新一次

    # ---- 协调器持有的状态（只读转发，保证窗口与协调器只有一个数据源） ----

    @property
    def measurement_controller(self):
        return self.coordinator.controller

    @property
    def gui_data_service(self):
        return self.coordinator.gui_data_service

    @property
    def config(self):
        return self.coordinator.config

    @property
    def prepared_run(self):
        return self.coordinator.measurement_session.prepared_run

    @property
    def loaded_data(self):
        return self.visualization_page.loaded_data

    @property
    def frequency_list(self):
        return self.visualization_page.frequency_list

    @property
    def current_freq_index(self):
        return self.visualization_page.current_freq_index

    @property
    def real_time_data(self):
        return self.coordinator.realtime_buffer.data

    @property
    def rt_frequency_list(self):
        return self.coordinator.realtime_buffer.frequencies

    @property
    def rt_current_freq_index(self):
        return self.coordinator.realtime_buffer.current_index

    def init_ui(self):
        """初始化用户界面：欢迎页/工作区堆栈；运行状态在测量页左栏内。"""
        central_widget = QWidget()
        self.setCentralWidget(central_widget)

        self.view_stack = QStackedWidget()
        self.welcome_page = WelcomePage()
        self.welcome_page.mode_selected.connect(self._enter_test_mode)
        self.welcome_page.load_config_requested.connect(
            self.load_configuration_from_welcome
        )
        self.view_stack.addWidget(self.welcome_page)

        self.measurement_workspace = MeasurementWorkspace(MEASUREMENT_STAGES)
        self.measurement_workspace.configuration_requested.connect(
            self._open_workspace_configuration
        )
        self.tab_widget = QTabWidget()
        self.tab_widget.setObjectName("mainTabs")
        self.tab_widget.setDocumentMode(True)
        self.measurement_workspace.set_content(self.tab_widget)
        self.stage_result_picker = StageResultPicker(self)
        self.stage_result_picker.selected.connect(
            lambda path: dispatch_selected_result(self, path)
        )
        self._pending_stage_result_loader = None
        self._register_pages()
        self.measurement_workspace.animations_changed.connect(
            self._apply_page_animations
        )
        self.mode_badge = self._build_mode_badge()
        # 标签宿主与外壳之间只有一条同步路径：阶段导航、页头同步、阶段停用都在这里。
        self.workspace_binding = WorkspaceBinding(
            self.measurement_workspace,
            self.tab_widget,
            self.pages,
            mode_badge=self.mode_badge, controller=self.measurement_controller,
        )
        self.measurement_workspace.stage_selected.connect(
            self.workspace_binding.navigate
        )
        # 标签栏是隐藏的内部宿主；保留 setDrawBase(False) 是为了“显示标签栏”的回退
        # 路径：分段选择器样式不要底边基线，否则宽度变化后会露出一个空的长灰框。
        self.tab_widget.tabBar().setDrawBase(False)
        self.tab_widget.tabBar().hide()
        # 电源配置是整屏步骤：在标签页之外创建，进入工作区前单独切页；测试配置页与它由
        # 同一个编辑器装配成共享草稿。
        self.power_page = self.create_power_page()
        # 页面一建好就对齐只读态：绕过欢迎页也不能先呈现为可编辑。
        self.configuration_editor.set_read_only(
            self.coordinator.editing_read_only_reason()
        )
        self.measurement_workspace.add_right_widget(self.mode_badge)
        self.workspace_binding.reset_identity()

        self.workspace_page = QWidget()
        workspace_layout = QVBoxLayout(self.workspace_page)
        workspace_layout.setContentsMargins(0, 0, 0, 0)
        workspace_layout.setSpacing(0)
        # 标签页占满工作区：状态面板不在右侧另占一栏，而是挂在当前测量页左栏的
        # “测量控制”下方，把横向空间整块留给结果表与频点浏览图。
        workspace_layout.addWidget(self.measurement_workspace, 1)
        self.create_status_panel()
        self.view_stack.addWidget(self.workspace_page)

        # 仪表配置是欢迎页之后的整屏页面，不登记进标签栏：先选设备，再配测试参数，
        # 最后由测试配置页的“连接仪器”提交最终动作。仪表配置页只依赖配置
        # 会话的窄接口，不持有配置页实例；面板回写由窗口装配给会话。
        self.configuration_session = ConfigurationSession(self.test_config_page)
        self.connection_page = InstrumentSetupPage(
            self.configuration_session,
            scanner_factory=build_device_scanner_factory(self.paths),
        )
        self.connection_page.next_requested.connect(self._open_rack_overview_page)
        self.connection_page.return_welcome_requested.connect(self._return_to_welcome)
        self.connection_page.log_message.connect(self.add_log_message)
        self.test_config_page.discovery_message.connect(self.connection_page.log_message.emit)
        self.configuration_session.attach_discovery_panel(
            self.connection_page.discovery_panel
        )
        self.view_stack.insertWidget(1, self.connection_page)
        self.rack_page = RackOverviewPage(self)
        self.rack_page.next_requested.connect(self._open_test_configuration_page)
        self.rack_page.back_requested.connect(
            lambda: self._return_to_connection_page(keep_results=True)
        )
        self.view_stack.insertWidget(2, self.rack_page)
        self.power_page.back_requested.connect(self._return_to_rack_page)
        self.power_page.next_requested.connect(self._open_workspace_configuration)
        self.view_stack.insertWidget(3, self.power_page)
        if self._quick_wizard_views:
            self.welcome_page.use_quick_view()
            self.connection_page.use_quick_view()
            self.rack_page.use_quick_view()
            self.power_page.use_quick_form()
        if self.quick_configuration_wizard:
            self.test_config_page.use_quick_form()
            self.view_stack.currentChanged.connect(self._cancel_scan_when_leaving_discovery)

        central_layout = QVBoxLayout(central_widget)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.setSpacing(0)
        central_layout.addWidget(self.view_stack)

        self.view_stack.setCurrentWidget(self.welcome_page)
        # 初始标签页就是“测试配置”：进入工作区后右侧不应出现运行状态。
        self._sync_status_panel_visibility()
        self.workspace_binding.sync()

    def _build_mode_badge(self):
        """当前测试模式徽标（只读展示），显示在工作台页头右侧。"""
        self.mode_badge = WorkspaceStatusBadge(mode_text(None))
        return self.mode_badge

    def _enter_test_mode(self, driver_enabled: bool) -> None:
        # 欢迎页开始的是一轮新的测试会话。实时频点属于上一轮测量事实，不能随配置
        # 一起带入新会话，否则胶片条会在尚未开始驱动映射/主功放测量时显示旧频点。
        self._clear_realtime_measurement_state()
        config = apply_test_mode(dict(self.coordinator.load_configuration()), driver_enabled)
        self.coordinator.config = config
        self.configuration_editor.apply_config(config)
        self.configuration_editor.set_test_mode(driver_enabled)
        read_only_reason = self.coordinator.editing_read_only_reason()
        self.configuration_editor.set_read_only(read_only_reason)
        if read_only_reason:
            self.add_log_message(f"配置只读: {read_only_reason}")
        # 正常流程会经过仪器排布；每次从欢迎页进入都保证电源页“上一步”可用。
        self.power_page.back_btn.setVisible(True)
        self._clear_loaded_rack_layout()
        self.workspace_binding.start_session(driver_enabled)
        self.tab_widget.setCurrentIndex(0)
        self.coordinator.begin_device_selection()
        self.connection_page.enter()
        self.view_stack.setCurrentWidget(self.connection_page)
        self._sync_status_panel_visibility()

    def _open_rack_overview_page(self) -> None:
        """仪表配置完成：先在“仪器排布”确认电源架位，再进入测试配置页。"""
        cards = [card for card in self.connection_page.discovery_panel.cards()
                 if card.is_checked()]
        # 卡片起点必须在选择页仍可见、布局尚未因切页而变化时冻结；隐藏页面后再取
        # mapToGlobal()，部分 Qt 布局/滚动容器会给出已经失效的全局位置。
        entries = RackOverviewPage.entries_from_cards(cards)
        self.view_stack.setCurrentWidget(self.rack_page)
        self.rack_page.enter(entries, driver_enabled=self._current_driver_mode())
        self._restore_loaded_rack_layout()

    def _open_test_configuration_page(self) -> None:
        """排布完成：进整屏电源配置页，把排布页的电源卡片展开成通道卡片。"""
        # 与选择页卡片起点一样，排布卡片的屏幕位置也要在来源页隐藏前读取。
        start_rects = {} if self._quick_wizard_views else self.rack_page.power_tile_rects_global()
        self.coordinator.begin_configuration()
        # 新测试会话的第一次进入从电源初始值开始；本次会话内返回再进入保留已填参数。
        self.power_page.enter()
        self.power_page.set_rack_slots(self.rack_page.slot_assignments())
        self._remember_rack_layout()
        self.view_stack.setCurrentWidget(self.power_page)
        self._sync_status_panel_visibility()
        self._sync_finalize_entry()
        self.power_page.play_card_morph(start_rects)

    def _open_workspace_configuration(self) -> None:
        """电源配置完成：回工作区的“测试配置”标签页，继续参数与连接。

        电源配置本身是整屏步骤，不占标签；工作区的标签栏与右侧状态面板到这里才
        重新出现。
        """
        self.tab_widget.setCurrentIndex(self.tab_widget.indexOf(self.test_config_page))
        self.view_stack.setCurrentWidget(self.workspace_page)
        self._sync_status_panel_visibility()
        self._sync_finalize_entry()

    def _return_to_power_configuration(self) -> None:
        """测试配置页“上一步”：回上一级电源配置页，两页参数原地保留。

        不调用 ``power_page.enter()``：电源页只在首次进入重置一次，往返不丢参数。
        """
        self.view_stack.setCurrentWidget(self.power_page)
        self._sync_status_panel_visibility()
        self._sync_finalize_entry()

    def _return_to_rack_page(self) -> None:
        """电源配置页“上一步”：回仪器排布页，保留已摆放的格位与卡片。"""
        self.power_page.finish_card_morph()
        self.rack_page.restore_after_next()
        self.view_stack.setCurrentWidget(self.rack_page)
        self._sync_status_panel_visibility()
        self._sync_finalize_entry()

    def _return_to_connection_page(self, *, keep_results: bool = False) -> None:
        """排布页“上一步”：回仪表配置页；``keep_results`` 为假时重新查找，否则保留结果。"""
        enter = self.connection_page.resume if keep_results else self.connection_page.enter
        enter()
        self.view_stack.setCurrentWidget(self.connection_page)
        self._sync_status_panel_visibility()

    def _current_driver_mode(self) -> bool:
        """当前配置会话的驱动模式；测量进行中始终使用冻结运行的模式。"""
        binding = getattr(self, "workspace_binding", None)
        mode = binding.driver_mode() if binding is not None else None
        if mode is None or self.measurement_controller.state.is_active:
            return self.coordinator.measurement_session.amplifier_driver_mode()
        return mode

    def _return_to_welcome(self) -> None:
        """返回欢迎页：先作废本次查找，再放弃会话，清理成功才切页。"""
        # 顺序不能反：迟到扫描结果要先失效；端口没清干净就不能进入欢迎页。
        self.connection_page.discovery_panel.clear_results()
        if self.coordinator.abandon_current_session():
            self.workspace_binding.reset_identity()
            self._clear_loaded_rack_layout()
            self.view_stack.setCurrentWidget(self.welcome_page)

    def _cancel_scan_when_leaving_discovery(self, index: int) -> None:
        if self.view_stack.widget(index) is not self.connection_page:
            self.connection_page.discovery_panel.cancel_scan()

    def _register_pages(self):
        """构造标签页并登记；测量页面通过共享 controller 连接。

        电源配置不在标签页里：它由 :meth:`create_power_page` 单独创建，作为排布页
        之后的整屏步骤。
        """
        context = PageContext(
            controller=self.measurement_controller,
            config_path_provider=self.coordinator.measurement_session.measurement_config_path,
            run_provider=self.coordinator.measurement_session.resolve_measurement_session,
            driver_mode_provider=self._current_driver_mode,
            connection_dialog_factory=lambda kind, parent: ConnectionDialog(kind, parent),
            plot_widget_factory=lambda parent: QuickPlotWidget(parent, show_nav_buttons=True),
            log_callback=self.add_log_message,
            error_callback=lambda message: self.on_measurement_error(message),
            archival_location_provider=self.coordinator.measurement_session.archival_location,
            archival_run_id_provider=self.coordinator.measurement_session.current_run_id,
            driver_realtime_data_callback=self.coordinator.store_realtime_data,
            amplifier_realtime_data_callback=self.coordinator.store_realtime_data,
            clear_realtime_callback=self.clear_real_time_data,
            build_configuration=self.create_test_config_tab,
            build_visualization=self.create_visualization_tab,
        )
        self.pages = {}
        for definition, page in build_pages(context):
            self.pages[definition.key] = page
            self.tab_widget.addTab(page, definition.title)
        self._active_page_index = self.tab_widget.currentIndex()
        self.tab_widget.currentChanged.connect(self._on_page_changed)
        self._page_signals_connected = True
        pages = list(self.pages.values())
        if 0 <= self._active_page_index < len(pages) and hasattr(
            pages[self._active_page_index], "on_activated"
        ):
            pages[self._active_page_index].on_activated()
        self.cable_loss_page = self.pages["cable_loss"]
        self.driver_mapping_page = self.pages["driver_mapping"]
        self.amplifier_page = self.pages["amplifier"]
        self._bind_stage_start_guards()
        # 驱动映射页只属于有驱放测试；欢迎页选择模式后再决定是否显示。
        self._driver_mapping_tab_index = self.tab_widget.indexOf(self.driver_mapping_page)
        self.cable_loss_page.load_result_requested.connect(self._load_cable_loss_result)
        self.driver_mapping_page.load_cable_loss_requested.connect(
            self._load_driver_mapping_cable_loss
        )
        self.amplifier_page.load_cable_loss_requested.connect(
            self._load_amplifier_cable_loss
        )
        self.amplifier_page.load_driver_mapping_requested.connect(
            self._load_amplifier_driver_mapping
        )

    def _apply_page_animations(self, enabled: bool) -> None:
        """把工作台的动效开关转发给页面里自绘的读数条。

        外壳仍拥有开关：它只发一个布尔值，页面只把读数条的淡入与呼吸点落到静态
        外观；没有自绘动效的页面（线损结果带、测试配置、可视化）自然跳过。
        """
        for page in getattr(self, "pages", {}).values():
            setter = getattr(page, "set_animations_enabled", None)
            if callable(setter):
                setter(enabled)

    def _on_page_changed(self, index):
        """Keep page activation hooks aligned with the visible tab.

        并不是每个页面都实现激活钩子（例如只读的可视化页）；缺少钩子时直接跳过，
        而不是让每次切换标签页都抛 ``AttributeError``。
        """
        previous = getattr(self, "_active_page_index", -1)
        if previous == index:
            return
        pages = list(getattr(self, "pages", {}).values())
        if 0 <= previous < len(pages) and hasattr(pages[previous], "on_deactivated"):
            pages[previous].on_deactivated()
        if 0 <= index < len(pages) and hasattr(pages[index], "on_activated"):
            pages[index].on_activated()
        self._active_page_index = index
        self._sync_status_panel_visibility()
        self.workspace_binding.sync()

    def _sync_status_panel_visibility(self) -> None:
        """把唯一的运行状态面板挂到当前测量页左栏。

        只有三个测量页有 ``status_slot``：面板固定一行，贴在“测量控制”以下的槽
        顶部。其它页面没有这块位置，面板在那里收起；它仍是全部消息的接收方，
        消息照常入队，切回任一测量页时原样出现。
        """
        panel = getattr(self, "status_panel", None)
        if panel is None:
            return
        slot = self._current_status_slot()
        previous = getattr(self, "_status_panel_slot", None)
        if slot is previous:
            return
        if previous is not None:
            previous.unmount(panel)
        self._status_panel_slot = slot
        if slot is None:
            panel.hide()
            return
        slot.mount(panel)

    def _current_status_slot(self):
        """当前标签页给状态面板准备的位置；非测量页返回 ``None``。"""
        current = self.tab_widget.currentWidget()
        for page in getattr(self, "pages", {}).values():
            if page is current:
                return getattr(page, "status_slot", None)
        return None

    def create_test_config_tab(self):
        """创建测试配置选项卡；配置页与协调器在这里互相登记。"""
        tab = TestConfigurationPage(self.config, self)
        tab.save_requested.connect(self.save_config)
        tab.finalize_run_requested.connect(self._finalize_run)
        tab.cancel_connection_requested.connect(self._connection_binding.cancel)
        tab.retry_cleanup_requested.connect(self._connection_binding.retry_cleanup)
        tab.recover_connection_requested.connect(self._connection_binding.recover_instrument_connection)
        tab.power_step_requested.connect(self._return_to_power_configuration)
        tab.validation_failed.connect(
            lambda message: self.add_log_message(f"配置校验失败: {message}")
        )
        self.test_config_page = tab
        self.coordinator.bind_test_config_page(tab)
        return tab

    def create_power_page(self):
        """创建整屏电源配置页，并把它接入共享编辑状态。

        电源配置是排布页之后的整屏步骤，不再登记进工作区标签栏；它和测试配置页仍由
        同一个 :class:`ConfigurationEditor` 装配成一份共享草稿。
        """
        page = PowerConfigurationPage(self.config, self)
        self.power_page = page
        page.bind_controller(self.measurement_controller)
        self.coordinator.bind_power_page(page)
        self.configuration_editor = ConfigurationEditor(
            self.test_config_page,
            page,
            log=self.add_log_message,
        )
        self.coordinator.configuration_editor = self.configuration_editor
        return page

    def create_visualization_tab(self):
        """创建数据可视化选项卡（浏览历史结果，并对已加载结果另存为）"""
        self.visualization_page = VisualizationPage(
            # 历史查看状态归只读视图模型：列表、选中项、已加载结果与频率浏览。
            history=HistoryViewModel(self.gui_data_service.results),
            # 另存为只有一个应用层实现：页面只提交“对哪条结果、哪种格式”的导出请求。
            export_service=self.gui_data_service.export_requests,
            # 报告查看按已加载结果定位归档产物：页面不解析结果标识或路径。
            run_history_service=self.gui_data_service.run_history,
            log_callback=self.add_log_message,
            parent=self,
        )
        self.load_data_btn = self.visualization_page.load_data_btn
        self.open_report_button = self.visualization_page.open_report_button
        self.save_as_button = self.visualization_page.save_as_button
        self.save_as_menu = self.visualization_page.save_as_menu
        self.freq_prev_btn = self.visualization_page.freq_prev_btn
        self.freq_label = self.visualization_page.freq_label
        self.freq_next_btn = self.visualization_page.freq_next_btn
        self.data_plot_widget = self.visualization_page.data_plot_widget
        return self.visualization_page

    def create_status_panel(self):
        """创建唯一的运行状态面板。

        面板先隐藏；页面切换时由 :meth:`_sync_status_panel_visibility` 挂进当前
        测量页左栏的 ``status_slot``。测量进度由频点数据与阶段条表达，面板不再
        提供第二条进度条。
        """
        self.status_panel = StatusPanel(parent=self)
        self.status_panel.hide()
        self._status_panel_slot = None

    # ---- 配置快照与连接入口（动作在 ConfigurationSnapshotActions） ----
    def _finalize_run(self):
        """执行一次最终化事务；连接成功且端口提交后才进入测量区。"""
        page = getattr(self, "test_config_page", None)
        if page is None or self.coordinator.state is RunFlowState.FINALIZING:
            return
        editor = getattr(self, "configuration_editor", None)
        if editor is not None:
            editor.set_finalizing(True)
        started = self.coordinator.finalize_configuration(
            self._bind_instrument_worker_signals
        )
        if not started:
            self._restore_test_config_page()
        elif self.coordinator.measurement_session.is_simulated_run_active():
            self.on_instrument_connected()

    def _restore_test_config_page(self):
        """恢复测试配置页控件并按协调器状态同步最终按钮语义。"""
        editor = getattr(self, "configuration_editor", None)
        if editor is not None:
            editor.set_finalizing(False)
        self._sync_finalize_entry()

    def _sync_finalize_entry(self):
        page = getattr(self, "test_config_page", None)
        if page is not None:
            page.set_reconnect_required(self.coordinator.can_reconnect_current_run())
            page.set_cleanup_required(self.coordinator.state is RunFlowState.MANUAL_CLEANUP_REQUIRED)
            page.set_connection_recovering(self.coordinator.instrument_recovery_in_progress() is True)
        # 执行上下文切换后页头身份可能变化；配置保存/加载本身不创建执行上下文。
        binding = getattr(self, "workspace_binding", None)
        if binding is not None:
            binding.sync_run_identity(self.coordinator.measurement_session.current_run_id())

    def _bind_instrument_worker_signals(self, worker):
        return self._connection_binding.bind(worker)

    def on_instrument_controller_ready(self, controller):
        """连接结果：由协调器原子提交新端口与待提交运行。"""
        if not self.coordinator.commit_finalization(controller):
            self.add_log_message("仪器端口未提交")

    def on_instrument_connected(self):
        """连接完成：只有协调器已交出正式运行或仿真运行才进入测量区。

        正式连接与仿真运行共用这一条交接路径，但都不自动开始测量；最终入口只把
        运行身份交给工作区，不打开任何端口。
        """
        if not self.coordinator.measurement_session.measurement_session_ready():
            self._restore_test_config_page()
            self.add_log_message("仪器连接结束但最终动作未提交；配置页保留，可重试")
            return
        self.add_log_message(self.coordinator.measurement_session.measurement_entry_message())
        self._restore_test_config_page()
        # 提交成功后本次运行才成为当前运行：控制台从这一刻读到运行时间，徽标显示测试模式。
        self.workspace_binding.bind_run_identity(
            self.coordinator.measurement_session.current_run_id(), self.coordinator.measurement_session.amplifier_driver_mode()
        )
        self.refresh_run_stage_statuses()
        # 先让工作区可见，再切页：页面在 on_activated 里看到的是可见的宿主。
        self.view_stack.setCurrentWidget(self.workspace_page)
        self._hand_over_to_first_stage()
        self._sync_status_panel_visibility()

    def _hand_over_to_first_stage(self) -> None:
        """仍停在测试配置页时前进到 01 线损测量；已在测量页时不打断。"""
        if self.tab_widget.currentWidget() is not self.test_config_page:
            return
        index = self.tab_widget.indexOf(self.cable_loss_page)
        if index < 0:
            return
        self.tab_widget.setCurrentIndex(index)

    def on_instrument_error(self, error_message):
        self.add_log_message(f"错误: {error_message}")
        QMessageBox.critical(self, "错误", error_message)
        self.coordinator.fail_finalization(error_message)
        self._restore_test_config_page()

    def on_instrument_stopped(self, reason):
        self.add_log_message(f"仪器连接线程已停止: {reason}")
        self.coordinator.cancel_finalization(reason)
        self._restore_test_config_page()

    def _on_measurement_controller_thread_finished(self):
        """测量线程结束后释放端口；端口所有权在协调器。"""
        self.coordinator.measurement_session.release_port_after_measurement()
        self.refresh_run_stage_statuses()
        self._sync_finalize_entry()

    def refresh_run_stage_statuses(self) -> None:
        """按当前运行 manifest 刷新阶段状态，并同步阻止已完成阶段重测。"""
        prepared = self.coordinator.measurement_session.prepared_run
        if prepared is None or not self.coordinator.measurement_session.measurement_session_ready():
            return
        try:
            statuses = self.coordinator.measurement_session.load_stage_statuses()
        except (OSError, ValueError) as error:
            self.add_log_message(f"刷新运行阶段状态失败: {error}")
            return
        self.workspace_binding.restore_stage_statuses(statuses)
        self.workspace_binding.refresh_controls()

    def _backfill_simulated_calibration(self, reference):
        """仿真运行阶段完成后回填下游页面校准来源；正式运行不做任何事。"""
        backfill_simulated_calibration(self, reference)

    def clear_real_time_data(self):
        """清除实时测量的历史数据（两个实时测量页面都提供同名缓存入口）。"""
        self._clear_realtime_measurement_state()
        self.add_log_message("已清除实时测量历史数据")

    def _clear_realtime_measurement_state(self) -> None:
        """清除本轮之外不可复用的实时数据，不产生用户日志。

        页面缓存负责图表/胶片条，协调器缓存负责状态上下文；三处必须一起清空，且
        新会话初始化时不能调用带日志的公开按钮动作。
        """
        self.coordinator.clear_realtime_data()
        self.driver_mapping_page.clear_realtime_buffer()
        self.amplifier_page.clear_realtime_buffer()

    def add_log_message(self, message: str):
        self.status_panel.add_log_message(message)

    def update_status(self):
        self.status_panel.update_status()

    def on_measurement_error(self, error_message):
        """显示 controller 转发的测量错误；端口生命周期由 controller 统一收尾。"""
        self.add_log_message(f"错误: {error_message}")
        QMessageBox.critical(self, "错误", error_message)

    def closeEvent(self, event):
        """Keep the window open unless the ordered shutdown completes."""
        event.ignore()
        if self._shutdown_window():
            event.accept()

    def _build_window_shutdown(self) -> WindowShutdown:
        invalidate_wiring = self.cable_loss_page.invalidate_wiring
        actions = CloseActions(
            confirm=lambda: confirm_with_wiring(self._confirm_exit, self.cable_loss_page.path2),
            invalidate_wiring=lambda: invalidate_wiring(stop_waiting=False),
            compensate_finalization=self._cancel_finalization_for_close,
            restore_configuration=self._restore_test_config_page,
            stop_scan=self.connection_page.close,
            release_pages=self._release_pages_for_close,
            report_failure=self._report_close_failure,
        )
        return WindowShutdown(self.coordinator, self.measurement_controller, actions)

    def _release_pages_for_close(self) -> None:
        # Visualization alone has asynchronous teardown: release it first so a
        # timeout leaves every measurement page connected and usable for retry.
        pages = sorted(self.pages.values(),
                       key=lambda page: not isinstance(page, VisualizationPage))
        for page in pages:
            if page.close() is False:
                raise RuntimeError(f"{type(page).__name__} 拒绝关闭")
        self.centralWidget().setEnabled(False)
        self._disconnect_page_signals()

    def _report_close_failure(self, message: str) -> None:
        self.statusBar().showMessage(message)
        self.add_log_message(message)

    def _disconnect_page_signals(self) -> None:
        """幂等断开页签切换信号；重复关闭不再触发 libpyside 断开警告。"""
        if not self._page_signals_connected:
            return
        if self.tab_widget.currentChanged.disconnect(self._on_page_changed) is False:
            raise RuntimeError("无法断开页面切换信号")
        self._page_signals_connected = False

    def _cancel_finalization_for_close(self) -> bool:
        """Keep shutdown's finalization compensation in the sole GUI boundary."""
        return self.coordinator.cancel_finalization("窗口关闭")

    def _confirm_exit(self) -> bool:
        """退出前的唯一确认点；返回 True 表示后续停止动作已获授权。"""
        reply = QMessageBox.question(
            self, "退出", "测试正在进行中，确定要退出吗？",
            QMessageBox.Yes | QMessageBox.No,
        )
        return reply == QMessageBox.Yes


def build_application(argv=None, *, paths: Any | None = None):
    """创建配置完成的 Qt 应用，不创建窗口或连接仪器。"""
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv if argv is None else argv)
    try:
        setup_logging(paths=paths or default_paths())
    except OSError as logging_error:
        # 日志目录不可写时仍要启动界面。这里不能用 ``get_logger``：正式日志尚未初始化，
        # 那条链路上的 NullHandler 会把消息吞掉；标准 logger 至少能落到 stderr。
        logging.getLogger(__name__).warning(
            "日志初始化失败（继续启动）: %s", logging_error
        )
    app.setApplicationName("PA自动测试系统")
    app.setApplicationVersion("1.0")
    app.setOrganizationName("PA Test Lab")
    # apply_light_theme 已经安装 build_stylesheet() 的结果（与 APPLICATION_STYLE 同源），
    # 这里不再重复 setStyleSheet：第二次应用会让 Qt 把所有存活控件再 polish 一遍。
    apply_light_theme(app)
    return app


def run_application(argv=None, window_factory=MainWindow):
    """创建并运行窗口，返回 Qt 事件循环退出码。"""
    app = build_application(argv)
    window = window_factory()
    window.show()
    # 显示后再定位一次：此时已能拿到真实屏幕（多屏环境的窗口所在屏），
    # 保证窗口完整落在可用区域内、不被任务栏遮挡。
    fit_window_to_screen(window)
    return app.exec()


def main():
    raise SystemExit(run_application())


__all__ = [
    "MainWindow", "build_application", "run_application", "main",
    "APPLICATION_STYLE", "apply_light_theme", "fit_window_to_screen",
]
