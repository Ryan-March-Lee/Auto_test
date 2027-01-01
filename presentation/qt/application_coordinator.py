"""GUI 运行协调器：装配配置、会话、仪器资源与测量子组件并转发稳定 API。

主窗口只负责窗口生命周期、页面注册和信号连接。配置读取、模板回退、双页草稿合并、
校验、回填与持久化由 :class:`ConfigurationEditingController` 负责；本协调器保留会话
兼容门禁，并委托最终化事务、仪器端口与 worker 管理器；页面测量查询与阶段收尾统一
经 :class:`MeasurementSession` 门面。配置保存与执行上下文创建是两件事：保存只写
配置，执行上下文只在“连接仪器”时创建。

协调器是 **Qt 表现层** 组件，但不接触任何具体控件：编辑控制器通过
:class:`TestConfigurationPagePort` 与 :class:`PowerConfigurationPagePort` 两个窄接口
与配置页交互，协调器通过注入的日志/告警/错误回调与窗口交互。两页的片段在本层合并成
唯一编辑草稿：测试配置页先写，独立电源页只覆盖自己负责的电源字段。

归属：presentation controller。它委托配置编辑控制器与正式运行最终化事务，并转接
application 用例（运行创建/加载、仪器端口生命周期），不读控件、不定义业务规则；规则来源仍是 :mod:`application.run_service`
与 :mod:`domain.configuration.rules`；正式配置文档由
:class:`application.configuration_authoring.ConfigurationAuthoringService` 生成（GUI
重构步骤 4），编辑控制器负责调用与保存。
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import (
    Any,
    Callable,
    Mapping,
)

from application.lifecycle.measurement_runtime import MeasurementTerminalSettlement

from application.configuration_authoring import (
    ConfigurationAuthoringService,
    ConfigurationEditingDocument,
)
from application.gui_data_service import GuiDataService
from application.dto.prepared_run import PreparedRun
from application.ports.configuration_snapshots import (
    ConfigurationSaveOutcome,
    ConfigurationSnapshot,
    ConfigurationSnapshotRepository,
)
from application.ports.stage_result_adoption import ExternalStageResultAdoptionPort

from .coordinator_factories import CoordinatorFactories
from .configuration_editor import ConfigurationEditor
from .configuration_editing import (
    MOCK_SIMULATION_READ_ONLY_REASON,
    ConfigurationEditingController,
    PowerConfigurationPagePort,
    TestConfigurationPagePort,
)
from .instrument_port_lifecycle import InstrumentPortManager
from .instrument_session import InstrumentSession
from .instrument_worker_manager import InstrumentWorkerManager
from .measurement_controller import MeasurementController
from .measurement_session import MeasurementSession
from .realtime_buffer import RealtimeMeasurementBuffer
from .run_finalization import RunFinalizationTransaction
from .run_flow_state import RunFlowState
from .run_session_state import RunSessionState
from .simulated_run import SimulatedRunContext
from .simulation_session import SimulationSession


class ApplicationCoordinator:
    """呈现层运行协调器：持有编辑控制器、运行契约及端口/worker 管理器。

    ``log`` / ``warn`` / ``error`` 是窗口提供的用户可见反馈通道，必须显式注入：
    协调器的失败路径不允许静默，缺少反馈通道时在构造阶段就失败，而不是在运行
    失败时丢消息。
    """

    def __init__(
        self,
        *,
        log: Callable[[str], Any],
        warn: Callable[[str, str], Any],
        error: Callable[[str], Any],
        factories: CoordinatorFactories,
        instrument_worker_factory: Callable[[Any], Any],
        instrument_recovery_worker_factory: Callable[[Any], Any],
        paths: Any | None = None,
        config_path: Any = None,
        gui_data_service: GuiDataService,
        configuration_snapshots: ConfigurationSnapshotRepository | None = None,
        stage_result_adoption_factory: Callable[[Any], ExternalStageResultAdoptionPort] | None = None,
        controller: MeasurementController | None = None,
        configuration_template: Callable[[], Mapping[str, Any]] | None = None,
        mock_paths: Any | None = None,
        configuration_migration_preview: Callable[..., Any] | None = None,
        configuration_migration_execute_root: Callable[..., Any] | None = None,
        configuration_migration_execute_snapshot: Callable[..., Any] | None = None,
    ) -> None:
        for name, callback in (("log", log), ("warn", warn), ("error", error)):
            if not callable(callback):
                raise TypeError(f"{name} 必须是可调用对象")
        if not isinstance(factories, CoordinatorFactories):
            raise TypeError("协调器必须显式注入 CoordinatorFactories")
        if not callable(instrument_worker_factory) or not callable(instrument_recovery_worker_factory):
            raise TypeError("连接与恢复 worker 工厂必须显式注入")
        if gui_data_service is None:
            raise TypeError("协调器必须显式注入 GUI 数据服务")
        if config_path is None and paths is None:
            raise TypeError("协调器必须显式注入配置路径或路径服务")
        self.paths = paths
        self.config_path = Path(config_path or self.paths.config_file)
        self.gui_data_service: GuiDataService = gui_data_service
        # 测量工厂可在构造期间同步查询仿真上下文；先建立空会话哨兵，配置与端口
        # 管理器就绪后再替换为完整事务，保持注入工厂的查询安全。
        self._simulation: SimulationSession | None = None
        self.controller: MeasurementController = controller or MeasurementController(
            factories.measurement_workers(
                simulated_context_provider=self.current_simulated_run
            ),
            self.measurement_config_path,
            resume_worker_factory=getattr(factories, "resume_workers", None),
        )
        # 阶段在 worker 创建前失败时没有线程结束事件；端口所有者必须自己收尾。
        self.controller.signals.stage_start_failed.connect(
            self._on_stage_start_failed
        )
        # Measurement construction may open a port and then fail. Its worker keeps
        # an unconfirmed-close reference; adopt it before the controller drops the
        # worker so the existing manual-cleanup/retry path remains the sole owner.
        error_signal = getattr(self.controller.signals, "error", None)
        if error_signal is not None:
            error_signal.connect(self._on_measurement_worker_error)
        thread_finished_signal = getattr(self.controller.signals, "thread_finished", None)
        if thread_finished_signal is not None:
            thread_finished_signal.connect(self._on_measurement_worker_thread_finished)
        terminal_settled_signal = getattr(self.controller.signals, "terminal_settled", None)
        if terminal_settled_signal is not None:
            terminal_settled_signal.connect(self._on_measurement_terminal_settled)
        self._terminal_settlement_observers: list[Callable[[Any], None]] = []
        self._last_terminal_settlement: MeasurementTerminalSettlement | None = None
        self._terminal_settling = False
        self.realtime_buffer = RealtimeMeasurementBuffer()
        self._log = log
        self._warn = warn
        self._error = error
        # 读取、模板回退、草稿合并、校验、持久化与错误状态归配置编辑控制器；运行身份归会话状态对象。
        self._configuration_editing = ConfigurationEditingController(
            configuration_provider=lambda: self.gui_data_service.configuration,
            configuration_template=configuration_template,
            configuration_snapshots=configuration_snapshots,
            configuration_author=self._author_configuration_document,
            configuration_version_classifier=ConfigurationAuthoringService().classify_version,
            configuration_template_validator=(
                ConfigurationAuthoringService().validate_template_document
            ),
            read_only_reason=lambda: ConfigurationAuthoringService().save_block_reason(
                ConfigurationEditingDocument.from_mapping(self.config)
            ),
            simulation_active=self.is_mock_mode,
            log=log,
            warn=warn,
            configuration_changed=lambda: self.run_status_changed(self.run_status_text()),
            configuration_persisted=lambda: self._finalization.on_configuration_persisted(),
            configuration_loaded=lambda mock_name: self._simulation.on_named_configuration_loaded(mock_name),
            configuration_migration_preview=configuration_migration_preview,
            configuration_migration_execute_root=configuration_migration_execute_root,
            configuration_migration_execute_snapshot=configuration_migration_execute_snapshot,
            configuration_migration_changed=lambda: self._notify_migration_state_changed(),
        )
        # 运行身份、pending 所有权和最终化标志集中持有；端口与 worker 分别由独立
        # 管理器唯一拥有。最终化事务只编排，协调器通过回调转接清理事实与页面反馈。
        self._run_session = RunSessionState()
        self._instrument_ports = InstrumentPortManager(log=log)
        self._simulation = SimulationSession(
            host=self,
            session=self._run_session,
            ports=self._instrument_ports,
            configuration=self._configuration_editing,
            preparation=factories.simulation_preparation,
            discard=factories.simulation_discard,
            port_factory=factories.simulation_port,
            mock_paths=None,
        )
        # 构造期间尚未建立会话；在就绪后登记路径，保持测试与装配端可替换性。
        self._mock_paths = mock_paths
        self._instrument_workers = InstrumentWorkerManager(
            connection_worker_factory=instrument_worker_factory,
            recovery_worker_factory=instrument_recovery_worker_factory,
            log=log,
            warn=warn,
            adopt_unreleased_port=self._remember_unreleased_port,
            close_handoff_port=self._close_and_record,
            on_connection_unreported=self._on_connection_worker_unreported,
            on_recovery_finished=self._on_instrument_recovery_finished,
        )
        self._finalization = RunFinalizationTransaction(
            host=self,
            session=self._run_session,
            ports=self._instrument_ports,
            workers=self._instrument_workers,
            configuration=self._configuration_editing,
            run_preparation=factories.run_preparation,
        )
        self._instrument_session = InstrumentSession(
            ports=self._instrument_ports,
            workers=self._instrument_workers,
            session=self._run_session,
            controller=self.controller,
            log=lambda message: self._log(message),
            warn=lambda title, message: self._warn(title, message),
            state_provider=lambda: self._state,
            set_state=lambda state: self._set_state(state),
            measurement_is_active=lambda: self._measurement_is_active(),
            refuse_while_measuring=lambda title: self._refuse_while_measuring(title),
            run_status_text=lambda: self.run_status_text(),
            run_status_changed=lambda text: self.run_status_changed(text),
            abandon_pending_run=lambda: self.abandon_pending_run(),
            abort_finalization=lambda reason: self._abort_finalization(reason),
            notify_recovery_settled=lambda: self._notify_instrument_recovery_settled(),
            notify_finalization_settled=lambda: self._notify_finalization_settled(),
        )
        self._measurement_session = MeasurementSession(
            host=self,
            simulation=self._simulation,
            controller=self.controller,
            config_path_provider=lambda: self.config_path,
            stage_result_adoption_factory=stage_result_adoption_factory,
        )
        self._state = RunFlowState.DEVICE_SELECTION
        self._finalization_settled_observers: list[Callable[[], None]] = []
        self._recovery_settled_observers: list[Callable[[], None]] = []
        self._migration_state_observers: list[Callable[[], None]] = []

    def add_instrument_recovery_settled_observer(self, observer: Callable[[], None]) -> None:
        """登记恢复线程真实退出后的窗口通知，不依赖业务 finished 信号。"""
        if not callable(observer):
            raise TypeError("仪器恢复收尾观察者必须是可调用对象")
        self._recovery_settled_observers.append(observer)

    def _notify_instrument_recovery_settled(self) -> None:
        for observer in tuple(self._recovery_settled_observers):
            self._run_cleanup_safely(observer, "刷新仪器恢复页面状态失败")

    def add_finalization_settled_observer(self, observer: Callable[[], None]) -> None:
        """登记窗口的最终化收尾通知；不向事务注入页面对象。"""
        if not callable(observer):
            raise TypeError("最终化收尾观察者必须是可调用对象")
        self._finalization_settled_observers.append(observer)

    def _notify_finalization_settled(self) -> None:
        for observer in tuple(self._finalization_settled_observers):
            self._run_cleanup_safely(observer, "刷新最终化页面状态失败")

    # ---- 测量终态结算观察 ----

    def add_terminal_settlement_observer(self, observer: Callable[[Any], None]) -> None:
        """登记测量尝试终态结算（身份事实+线程退出+端口释放结论）观察者。"""
        if not callable(observer):
            raise TypeError("测量终态结算观察者必须是可调用对象")
        self._terminal_settlement_observers.append(observer)

    def last_terminal_settlement(self) -> MeasurementTerminalSettlement | None:
        """最近一次已汇合的测量尝试终态结算包（只读，供页面延迟挂载时取用）。"""
        return self._last_terminal_settlement

    # ---- 配置迁移状态观察 ----

    def add_migration_state_observer(self, callback: Callable[[], None]) -> Callable[[], None]:
        """登记迁移状态观察者并返回取消注册函数；单个观察者异常不影响业务结果。"""
        if not callable(callback):
            raise TypeError("配置迁移状态观察者必须是可调用对象")
        self._migration_state_observers.append(callback)

        def unregister() -> None:
            try:
                self._migration_state_observers.remove(callback)
            except ValueError:
                return

        return unregister

    def _notify_migration_state_changed(self) -> None:
        for observer in tuple(self._migration_state_observers):
            if not self._run_cleanup_safely(observer, "刷新配置迁移状态失败"):
                self._warn("配置升级", "刷新配置迁移状态失败，请重新打开升级预览核对")

    @property
    def migration_pending(self) -> bool:
        """当前文档是否为 1.1 且存在未确认的迁移预览。"""
        return self._configuration_editing.migration_pending

    @property
    def migration_preview(self) -> Any:
        """当前待确认的迁移预览 DTO；无预览时为 ``None``。"""
        return self._configuration_editing.migration_preview

    @property
    def migration_result(self) -> Any:
        """最近一次迁移执行结果 DTO；未执行或已取消时为 ``None``。"""
        return self._configuration_editing.migration_result

    @property
    def migration_message(self) -> str:
        """最近一次迁移确认后的用户可见结果文案。"""
        return self._configuration_editing.migration_message

    @property
    def migration_validation_issues(self) -> tuple[Any, ...]:
        """最近一次迁移结果携带的校验问题。"""
        return self._configuration_editing.migration_validation_issues

    def request_configuration_migration_preview(self) -> bool:
        """转发编辑控制器：为当前 1.1 文档重新生成待确认升级预览。"""
        return self._configuration_editing.request_configuration_migration_preview()

    def confirm_configuration_migration(
        self,
        *,
        confirm_power_reference: bool = False,
        driver_max_input_power: Any = None,
    ) -> bool:
        """转发编辑控制器：按同一预览指纹执行一次显式确认的迁移。"""
        return self._configuration_editing.confirm_configuration_migration(
            confirm_power_reference=confirm_power_reference,
            driver_max_input_power=driver_max_input_power,
        )

    def cancel_configuration_migration(self) -> bool:
        """转发编辑控制器：取消待确认预览且不修改草稿或文件。"""
        return self._configuration_editing.cancel_configuration_migration()

    # ---- 仪器 worker 兼容门面 ----

    @property
    def measurement_session(self) -> MeasurementSession:
        """页面使用的稳定测量门面；运行解析、阶段采用和归档定位的唯一入口。"""
        return self._measurement_session

    @property
    def instrument_worker(self) -> Any:
        return self._instrument_workers.connection_worker

    @instrument_worker.setter
    def instrument_worker(self, worker: Any) -> None:
        self._instrument_workers.connection_worker = worker

    @property
    def _instrument_worker_factory(self) -> Callable[[Any], Any]:
        return self._instrument_workers.connection_worker_factory

    @_instrument_worker_factory.setter
    def _instrument_worker_factory(self, factory: Callable[[Any], Any]) -> None:
        self._instrument_workers.connection_worker_factory = factory

    @property
    def _instrument_recovery_worker_factory(self) -> Callable[[Any], Any]:
        return self._instrument_workers.recovery_worker_factory

    @_instrument_recovery_worker_factory.setter
    def _instrument_recovery_worker_factory(self, factory: Callable[[Any], Any]) -> None:
        self._instrument_workers.recovery_worker_factory = factory

    @property
    def _connection_thread_lifecycle(self) -> Any:
        return self._instrument_workers.connection_thread_lifecycle

    @property
    def _connection_cleanup(self) -> Callable[[], None] | None:
        return self._instrument_workers.connection_cleanup

    @_connection_cleanup.setter
    def _connection_cleanup(self, cleanup: Callable[[], None] | None) -> None:
        self._instrument_workers.connection_cleanup = cleanup

    @property
    def _connection_cleanup_pending(self) -> bool:
        return self._instrument_workers.connection_cleanup_pending

    # ---- 仪器端口兼容门面 ----

    @property
    def instrument_ctrl(self) -> Any:
        return self._instrument_ports.current_port

    @instrument_ctrl.setter
    def instrument_ctrl(self, controller: Any) -> None:
        self._instrument_ports.current_port = controller

    @property
    def _unreleased_ports(self) -> tuple[Any, ...]:
        """迁移期只读快照；未决清单的唯一写入者是端口管理器。"""
        return self._instrument_ports.unreleased_ports

    @_unreleased_ports.setter
    def _unreleased_ports(self, ports: Any) -> None:
        self._instrument_ports.replace_unreleased_ports(ports)

    # ---- 运行会话状态兼容门面 ----

    @property
    def prepared_run(self) -> Any:
        return self._run_session.prepared_run

    @prepared_run.setter
    def prepared_run(self, run: Any) -> None:
        self._run_session.prepared_run = run

    @property
    def background_run(self) -> Any:
        """上一次连接成功后保留、可供相同配置复用的执行上下文。"""
        return self._run_session.background_run

    @background_run.setter
    def background_run(self, run: Any) -> None:
        self._run_session.background_run = run

    @property
    def _pending_run(self) -> Any:
        return self._run_session.pending_run

    @_pending_run.setter
    def _pending_run(self, run: Any) -> None:
        # 迁移期兼容旧调用方；新代码必须用 register_pending 成对登记所有权。
        if run is None:
            self._run_session.clear_pending()
        else:
            self._run_session.register_pending(
                run, created_here=self._run_session.pending_run_created_here
            )

    @property
    def _pending_run_created_here(self) -> bool:
        return self._run_session.pending_run_created_here

    @_pending_run_created_here.setter
    def _pending_run_created_here(self, created_here: bool) -> None:
        self._run_session.set_pending_created_here(created_here)

    @property
    def _saved_configuration_pending(self) -> bool:
        return self._run_session.saved_configuration_pending

    @_saved_configuration_pending.setter
    def _saved_configuration_pending(self, pending: bool) -> None:
        self._run_session.saved_configuration_pending = pending

    @property
    def _reconnecting(self) -> bool:
        return self._run_session.reconnecting

    @_reconnecting.setter
    def _reconnecting(self, active: bool) -> None:
        self._run_session.reconnecting = active

    @property
    def connection_cancelling(self) -> bool:
        return self._run_session.connection_cancelling

    @connection_cancelling.setter
    def connection_cancelling(self, cancelling: bool) -> None:
        self._run_session.connection_cancelling = cancelling

    # ---- 运行流程状态 ----

    @property
    def state(self) -> RunFlowState:
        """当前运行流程状态；协调器是唯一写入方。"""
        return self._state

    def _set_state(self, state: RunFlowState) -> None:
        if state is self._state:
            return
        previous = self._state
        self._state = state
        self._log(f"运行流程状态: {previous.value} → {state.value}")
        self.run_status_changed(self.run_status_text())

    def begin_device_selection(self) -> None:
        """进入仪表配置页：仍在查找/选择设备。"""
        self._set_state(RunFlowState.DEVICE_SELECTION)

    def begin_configuration(self) -> None:
        """设备绑定已应用：进入测试配置；已提交运行不受影响。"""
        if self._state is RunFlowState.DEVICE_SELECTION:
            self._set_state(RunFlowState.CONFIGURING)

    def _measurement_is_active(self) -> bool:
        """测量线程是否正在使用当前端口；只读测量 controller 的状态。

        测量期间替换端口会让正在运行的用例失去设备，因此所有会保存配置、
        释放旧端口或重新打开仪器的入口都必须在动作前拒绝。
        """
        if self._terminal_settling:
            # 终态结算发生在 thread_finished 但 worker 引用尚未解除的窗口；
            # 线程已退出，端口可以在同一身份上结算释放。
            return False
        state = getattr(self.controller, "state", None)
        return (
            getattr(self.controller, "is_busy", False) is True
            or getattr(state, "is_active", False) is True
        )

    def _refuse_while_measuring(self, title: str) -> bool:
        """测量进行中时给出统一提示并返回 ``True``（调用方应立即失败）。"""
        if not self._measurement_is_active():
            return False
        message = "测量正在运行；请先结束或停止测量，再重新配置或连接仪器"
        self._log(message)
        self._warn(title, message)
        return True

    # ---- 配置页适配与编辑状态 ----

    @property
    def test_config_page(self) -> TestConfigurationPagePort | None:
        return self._configuration_editing.test_config_page

    @test_config_page.setter
    def test_config_page(self, page: TestConfigurationPagePort | None) -> None:
        self._configuration_editing.test_config_page = page

    @property
    def power_page(self) -> PowerConfigurationPagePort | None:
        return self._configuration_editing.power_page

    @power_page.setter
    def power_page(self, page: PowerConfigurationPagePort | None) -> None:
        self._configuration_editing.power_page = page

    @property
    def configuration_editor(self) -> ConfigurationEditor | None:
        return self._configuration_editing.configuration_editor

    @configuration_editor.setter
    def configuration_editor(self, editor: ConfigurationEditor | None) -> None:
        self._configuration_editing.configuration_editor = editor

    @property
    def config(self) -> dict[str, Any]:
        return self._configuration_editing.config

    @config.setter
    def config(self, config: dict[str, Any]) -> None:
        self._configuration_editing.config = config

    @property
    def seeded_configuration_from_template(self) -> bool:
        return self._configuration_editing.seeded_configuration_from_template

    @property
    def configuration_draft_origin(self) -> str:
        """当前配置草稿来源（磁盘或内存）；只读转发控制器状态。"""
        return self._configuration_editing.configuration_draft_origin

    @property
    def last_version_classification(self) -> Any:
        """最近一次磁盘加载的版本分类结果；只在控制器中保存。"""
        return self._configuration_editing.last_version_classification

    @property
    def configuration_snapshots(self) -> ConfigurationSnapshotRepository | None:
        """命名快照仓储门面；持久化状态仍由编辑控制器唯一持有。"""
        return self._configuration_editing.configuration_snapshots

    @configuration_snapshots.setter
    def configuration_snapshots(
        self, repository: ConfigurationSnapshotRepository | None
    ) -> None:
        self._configuration_editing.configuration_snapshots = repository

    @property
    def last_save_error(self) -> Exception | None:
        return self._configuration_editing.last_save_error

    @last_save_error.setter
    def last_save_error(self, failure: Exception | None) -> None:
        self._configuration_editing.last_save_error = failure

    @property
    def last_load_error(self) -> Exception | None:
        return self._configuration_editing.last_load_error

    @last_load_error.setter
    def last_load_error(self, failure: Exception | None) -> None:
        self._configuration_editing.last_load_error = failure

    @property
    def last_configuration_snapshot(self) -> ConfigurationSnapshot | None:
        return self._configuration_editing.last_configuration_snapshot

    @last_configuration_snapshot.setter
    def last_configuration_snapshot(
        self, snapshot: ConfigurationSnapshot | None
    ) -> None:
        self._configuration_editing.last_configuration_snapshot = snapshot

    def bind_test_config_page(self, page: Any) -> None:
        """登记配置页；页面只需实现 :class:`TestConfigurationPagePort` 的五个能力。"""
        self._configuration_editing.bind_test_config_page(page)
        self.run_status_changed(self.run_status_text())

    def bind_power_page(self, page: Any) -> None:
        """登记独立电源页；片段由编辑控制器合并进唯一的编辑草稿。"""
        self._configuration_editing.bind_power_page(page)

    def load_configuration(self) -> dict[str, Any]:
        """通过编辑控制器读取正式配置；缺失时按原行为从模板生成。"""
        return self._configuration_editing.load_configuration()

    def editing_read_only_reason(self) -> str | None:
        """当前编辑文档为何只读；可编辑时返回 ``None``。"""
        return self._configuration_editing.editing_read_only_reason()

    def configuration_rebuild_required(self) -> bool:
        """当前根配置是否为已停止支持、需要显式按模板重建的磁盘配置。"""
        return self._configuration_editing.configuration_rebuild_required()

    def rebuild_configuration_from_template(self) -> bool:
        """委托编辑控制器执行 1.0 根配置的显式备份后模板重建。"""
        return self._configuration_editing.rebuild_configuration_from_template()

    @property
    def _mock_paths(self) -> Any:
        return self._simulation._mock_paths

    @_mock_paths.setter
    def _mock_paths(self, paths: Any) -> None:
        self._simulation._mock_paths = paths

    @property
    def _simulated_run(self) -> SimulatedRunContext | None:
        return self._simulation.context if self._simulation is not None else None

    @_simulated_run.setter
    def _simulated_run(self, context: SimulatedRunContext | None) -> None:
        self._simulation._simulated_run = context

    @property
    def _mock_snapshot_name(self) -> str | None:
        return self._simulation.mock_snapshot_name

    @_mock_snapshot_name.setter
    def _mock_snapshot_name(self, name: str | None) -> None:
        self._simulation.set_mock_snapshot_name(name)

    # ---- Mock 仿真配置状态 ----

    def is_mock_mode(self) -> bool:
        """当前是否处于只读的 Mock/仿真会话（配置参数固定，不能真机连接）。"""
        return self._simulation.is_mock_mode() if self._simulation is not None else False

    def mock_configuration_name(self) -> str | None:
        """已加载的 Mock 快照显示名称；普通配置为 ``None``。"""
        return self._simulation.mock_snapshot_name

    def simulation_read_only_reason(self) -> str | None:
        """Mock 配置/仿真运行的只读原因；普通配置返回 ``None``。"""
        return MOCK_SIMULATION_READ_ONLY_REASON if self.is_mock_mode() else None

    # ---- 仿真运行上下文 ----

    @property
    def simulated_run(self) -> SimulatedRunContext | None:
        """当前已提交的仿真运行上下文；没有进入仿真运行时为 ``None``。"""
        return self._simulated_run

    def current_simulated_run(self) -> SimulatedRunContext | None:
        """worker 工厂查询仿真运行上下文的无副作用入口。"""
        return self._simulated_run

    def is_simulated_run_active(self) -> bool:
        """当前会话是否是一次仿真运行。"""
        return self._simulated_run is not None

    # ---- 测量门面兼容入口；页面逐步改为直接消费 measurement_session ----

    def current_result_paths(self) -> Any:
        return self._measurement_session.current_result_paths()

    def current_result_query(self) -> Any:
        return self._measurement_session.current_result_query()

    def adopt_external_stage_result(
        self,
        stage: str,
        path: str,
        *,
        digest: Any,
        consumer: str,
    ) -> bool | None:
        return self._measurement_session.adopt_external_stage_result(
            stage, path, digest=digest, consumer=consumer
        )

    def measurement_stage_start_reason(self, stage: str) -> str | None:
        return self._measurement_session.measurement_stage_start_reason(stage)

    def measurement_session_ready(self) -> bool:
        return self._measurement_session.measurement_session_ready()

    def measurement_entry_message(self) -> str:
        return self._measurement_session.measurement_entry_message()

    def resolve_measurement_session(self) -> Any:
        return self._measurement_session.resolve_measurement_session()

    def _sync_page_read_only(self) -> str | None:
        """把版本与 Mock 只读结论同步到两页；返回版本门禁原因。"""
        return self._configuration_editing.sync_page_read_only(
            self.simulation_read_only_reason()
        )

    def build_configuration_from_ui(self) -> dict[str, Any]:
        """按“测试配置页 → 电源页”的固定顺序合并同一份草稿。"""
        return self._configuration_editing.build_configuration_from_ui()

    def validate_configuration(self) -> bool:
        """统一校验两页；最终动作只在这里放行。"""
        return self._configuration_editing.validate_configuration()

    def update_configuration_from_ui(self) -> dict[str, Any]:
        """用页面读数替换共享草稿；版本只读或 Mock 会话保持原文档。"""
        return self._configuration_editing.update_configuration_from_ui()

    def _author_configuration_document(self, config: dict[str, Any]) -> dict[str, Any]:
        """把编辑草稿交给 application authoring 服务；控制器不导入配置业务实现。"""
        return ConfigurationAuthoringService().author_document(
            ConfigurationEditingDocument.from_mapping(config)
        )

    def save_configuration(self) -> bool:
        """委托编辑控制器保存正式配置；不创建或切换执行上下文。"""
        return self._configuration_editing.save_configuration()

    def save_named_configuration(
        self,
        display_name: str,
        *,
        rack_slots: Mapping[str, int] | None = None,
    ) -> ConfigurationSaveOutcome:
        """委托编辑控制器保存命名快照，保留部分成功语义。"""
        return self._configuration_editing.save_named_configuration(
            display_name, rack_slots=rack_slots
        )

    def load_named_configuration(
        self, path: str | Path, *, display_name: str | None = None,
        prepare_projection: Callable[[dict[str, Any]], None] | None = None,
    ) -> bool:
        """委托仿真会话执行命名快照加载与 Mock/正式会话互斥门禁。"""
        return self._simulation.load_named_configuration(
            path,
            display_name=display_name,
            prepare_projection=prepare_projection,
        )

    # ---- 运行契约 ----

    def measurement_config_path(self) -> str:
        return self._measurement_session.measurement_config_path()

    def resolve_measurement_run(self):
        return self._measurement_session.resolve_measurement_run()

    # ---- 放弃当前会话 ----

    def abandon_current_session(self) -> bool:
        return self._finalization.abandon_current_session()

    def _forget_session_run_identity(self) -> None:
        """只清除内存中的会话运行绑定，不触碰磁盘上的运行目录。

        调用前必须已确认端口清理成功且没有未提交运行：这里不撤销、不删除任何
        运行，因此清除引用不会让“已保存但尚未提交”的运行失去所有者。模拟身份
        与正式运行一起清除，保证返回欢迎页后不会把 Mock 只读状态带进下一份配置。
        """
        self._run_session.clear_identity()
        self._simulation.clear_identity()

    # ---- 最终化事务 ----

    def finalize_configuration(self, bind_signals: Callable[[Any], Callable[[], None]] | None = None) -> bool:
        return self._finalization.finalize_configuration(bind_signals)

    def _enter_simulated_run(self) -> bool:
        return self._simulation.enter()

    def _finalize_simulated_run(self) -> bool:
        return self._simulation.reconnect()

    def _refresh_run_status_safely(self) -> None:
        """尽力刷新运行状态文案；页面回调失败不能改变已经完成的事务结果。"""
        self._run_cleanup_safely(
            lambda: self.run_status_changed(self.run_status_text()),
            "刷新运行状态文案失败；界面将在下次同步时恢复",
        )

    def _run_cleanup_safely(self, cleanup: Callable[[], object], failure_message: str) -> bool:
        """记录清理/展示失败；调用方据此保留资源，不能改写已确定的事务结果。"""
        try:
            cleanup()
        except Exception as failure:  # noqa: BLE001 - 表现层清理失败只记录并允许重试
            self._log(f"{failure_message}: {failure}")
            return False
        return True

    def _enter_manual_cleanup(self, reason: str) -> None:
        """进入人工清理：直接提交状态字段，不依赖可能已经失败的页面回调。"""
        self._state = RunFlowState.MANUAL_CLEANUP_REQUIRED
        self._log(f"仿真运行需要人工清理: {reason}")
        self._refresh_run_status_safely()

    def prepare_pending_run(self) -> Any:
        return self._finalization.prepare_pending_run()

    def _stage_pending_run(self, run: Any, *, created_here: bool) -> None:
        self._finalization._stage_pending_run(run, created_here=created_here)

    def can_reconnect_current_run(self) -> bool:
        return self._finalization.can_reconnect_current_run()

    def _should_reconnect(self) -> bool:
        return self._finalization._should_reconnect()

    def commit_finalization(self, controller: Any) -> bool:
        return self._finalization.commit_finalization(controller)

    def fail_finalization(self, reason: str = "") -> bool:
        return self._finalization.fail_finalization(reason)

    def request_connection_cancel(self) -> bool:
        return self._finalization.request_connection_cancel()

    def cancel_finalization(self, reason: str = "") -> bool:
        return self._finalization.cancel_finalization(reason)

    def _abort_finalization(self, reason: str) -> bool:
        return self._finalization._abort_finalization(reason)

    def _require_manual_cleanup(self, reason: str) -> None:
        self._finalization._require_manual_cleanup(reason)

    def _on_measurement_worker_error(self, reason: str) -> None:
        if self._instrument_session.adopt_worker_unreleased_port():
            self._require_manual_cleanup(reason)

    def _on_measurement_worker_thread_finished(self) -> None:
        if self._instrument_session.adopt_worker_unreleased_port():
            self._require_manual_cleanup("测量线程结束但仪器端口仍未确认关闭")

    def _on_measurement_terminal_settled(self, settlement: Any) -> None:
        """在同一身份上汇合线程退出事实与端口释放结论，再交给页面刷新原任务。"""
        if not isinstance(settlement, MeasurementTerminalSettlement):
            return
        adopted = self._instrument_session.adopt_worker_unreleased_port()
        if adopted:
            self._require_manual_cleanup("测量线程结束但仪器端口仍未确认关闭")
            port_released = False
        elif self.has_unreleased_ports():
            # 同一端口可能已在业务失败/停止信号到达时被收管；仍必须保持人工清理阻断，
            # 绝不能在结算窗口把它降级成可重连状态。
            port_released = False
        elif not settlement.thread_exited:
            # 线程退出事实未确认时不能借结算窗口绕过运行中测量保护去释放端口，
            # 更不能把调用方传入的 thread_exited=False 改写为 True。
            port_released = False
        else:
            self._terminal_settling = True
            try:
                released = bool(self.release_port_after_measurement())
            finally:
                self._terminal_settling = False
            port_released = bool(
                released
                and not self.has_unreleased_ports()
                and self._state is not RunFlowState.MANUAL_CLEANUP_REQUIRED
            )
        final = replace(settlement, port_released=port_released)
        self._last_terminal_settlement = final
        gaps = final.gaps()
        if gaps:
            self._log("测量终态事实不完整，已阻断原页续测：" + "、".join(gaps))
        for observer in tuple(self._terminal_settlement_observers):
            self._run_cleanup_safely(
                lambda observer=observer: observer(final),
                "刷新测量终态页面状态失败",
            )

    def _adopt_worker_unreleased_port(self) -> bool:
        """最终化事务兼容入口；资源收管顺序由仪器会话唯一持有。"""
        return self._instrument_session.adopt_worker_unreleased_port()

    def has_pending_run(self) -> bool:
        return self._finalization.has_pending_run()

    def abandon_pending_run(self) -> bool:
        return self._finalization.abandon_pending_run()

    def _compensate_pending_run(self) -> bool:
        return self._finalization._compensate_pending_run()

    def _discard_pending_run(self, pending: Any) -> None:
        self._finalization._discard_pending_run(pending)

    def load_prepared_run(self, run_id: str) -> PreparedRun | None:
        """配置阶段：委托最终化事务重新打开已有执行会话。"""
        return self._finalization.load_prepared_run(run_id)

    def apply_run_configuration(self, prepared: Any) -> bool:
        """把已冻结运行配置深拷贝并同步到配置页；返回是否回填成功。"""
        return self._configuration_editing.apply_run_configuration(prepared)

    def run_status_text(self) -> str:
        return self._measurement_session.run_status_text()

    def run_status_changed(self, text: str) -> None:
        """把运行状态写进配置页；窗口可覆盖此方法改变展示位置。"""
        page = self.test_config_page
        if page is not None:
            page.set_run_status(text)

    def amplifier_driver_mode(self) -> bool:
        return self._measurement_session.amplifier_driver_mode()

    # ---- 自动归档结果的定位（供测量日志与“打开结果目录/报告”） ----

    def current_run_id(self) -> str | None:
        return self._measurement_session.current_run_id()

    def archival_location(
        self, run_id: str, relative_path: str | None = None
    ) -> str | None:
        return self._measurement_session.archival_location(run_id, relative_path)

    # ---- 仪器连接与端口生命周期 ----

    def connect_instruments(
        self, bind_signals: Callable[[Any], Callable[[], None]] | None = None
    ) -> bool:
        """委托最终化事务重新连接当前已提交运行；返回是否已启动。"""
        return self._finalization.connect_instruments(bind_signals)

    def accept_instrument_controller(self, controller: Any, *, run: Any = None) -> bool:
        """验证并提交新端口；资源事务的唯一入口由仪器会话持有。"""
        return self._instrument_session.accept_instrument_controller(controller, run=run)

    def release_instrument_port(self) -> bool:
        """释放当前端口；已连接运行随结果进入需重连或人工清理。"""
        return self._instrument_session.release_instrument_port()

    def release_instrument_for_new_run(self) -> bool:
        """切换运行前释放已连接端口；失败时保留未决引用并返回 ``False``。"""
        return self._instrument_session.release_instrument_for_new_run()

    def release_port_after_measurement(self) -> bool:
        return self._measurement_session.release_port_after_measurement()

    def _on_stage_start_failed(self, reason: str) -> None:
        """阶段在 worker 创建前失败：按异常阶段关闭端口。

        这条路径没有 worker 线程，因此不会有 ``thread_finished``；只把 controller 标成
        失败会让协调器继续持有未确认安全的端口，下一阶段还会把它当成可复用端口。
        端口管理器必须完成关闭，并由仪器会话进入需重连/人工处理。
        """
        self._log(f"阶段启动失败，按异常阶段收尾仪器端口: {reason}")
        self.release_port_after_measurement()

    def _close_and_record(self, port: Any, *, run: Any = None) -> bool:
        """委托管理器记录关闭事实；运行状态与补偿由对应子组件决定。"""
        return self._instrument_ports.close_port(port, run=run)

    def _remember_unreleased_port(self, port: Any, *, run: Any = None) -> None:
        if run is None:
            run = self.prepared_run if self.prepared_run is not None else self._pending_run
        self._instrument_ports.remember_unreleased_port(port, run=run)

    def has_unreleased_ports(self) -> bool:
        """是否存在清理未完成的端口（现场必须人工确认）。"""
        return self._instrument_ports.has_unreleased_ports()

    def unreleased_port_count(self) -> int:
        return self._instrument_ports.unreleased_port_count()

    @property
    def instrument_recovery_worker(self) -> Any | None:
        """当前恢复 worker；窗口只用于同步结束后的控件状态。"""
        return self._instrument_workers.recovery_worker

    def instrument_recovery_in_progress(self) -> bool:
        """是否正在执行用户触发的“恢复连接并清理”。"""
        return self.instrument_recovery_worker is not None

    def start_instrument_recovery(self) -> bool:
        """按已验证的冻结来源恢复连接并清理；不提交端口、不恢复测量。"""
        return self._instrument_session.start_instrument_recovery()

    def _on_instrument_recovery_finished(self, recovery_error: str, recovered_run: Any) -> None:
        """真实线程退出后应用恢复事实，并通知窗口解除恢复中的展示状态。"""
        self._instrument_session.on_instrument_recovery_finished(
            recovery_error, recovered_run
        )

    def retry_unreleased_ports(self) -> bool:
        """重试未决端口清理；返回是否已全部清理完成。"""
        return self._instrument_session.retry_unreleased_ports()

    def accepts_connection_worker_events(self) -> bool:
        """停止意图生效后，窗口不得再消费该 worker 的排队业务事件。"""
        return not (self.connection_cancelling or self._instrument_workers.connection_shutdown_requested)

    def instrument_worker_owns_port(self) -> bool:
        return self._instrument_workers.has_unadopted_ports()

    def instrument_worker_running(self) -> bool:
        return self._instrument_workers.running()

    def has_instrument_worker(self) -> bool:
        """是否仍持有连接或恢复 worker 引用（运行中，或已跑完但尚未收尾）。

        只判断“是否在运行”会漏掉一种状态：线程已经结束、引用还没清除，它可能带着
        未确认关闭的端口。窗口关闭必须先经停并收管这类 worker，不能因为
        :meth:`instrument_worker_running` 为 ``False`` 就跳过收尾。
        """
        return self._instrument_workers.has_worker()

    def _on_connection_worker_unreported(self) -> None:
        """worker 只报告事实；最终化补偿仍由最终化事务唯一决定。"""
        self._instrument_session.on_connection_unreported()

    def _cleanup_connection_worker(self, worker, *, report_unreported: bool = False, thread_exited: bool = False) -> bool:
        """迁移期兼容入口；线程、binding 与清理状态唯一由 worker 管理器持有。"""
        return self._instrument_workers.cleanup_connection(
            worker, report_unreported=report_unreported, thread_exited=thread_exited
        )

    def stop_instrument_worker(self, timeout_ms: int = 5000) -> bool:
        """有界停止；超时保留绑定，成功后丢弃迟到业务回调再收尾。

        正常结束由 ``QThread.finished`` 按 GUI 队列顺序交付结果；主动停止/关窗
        代表用户不再接受本次连接，因此不能先消费排队的 result 再提交运行。
        """
        return self._instrument_workers.stop(timeout_ms)

    # ---- 实时数据上下文 ----

    def store_realtime_data(self, data: Any) -> bool:
        """把测量实时数据写入聊天上下文缓存；页面绘图由页面自己负责。"""
        if not isinstance(data, dict) or "frequency" not in data:
            return False
        return self.realtime_buffer.store(data)

    def clear_realtime_data(self) -> None:
        self.realtime_buffer.clear()


__all__ = [
    "ApplicationCoordinator",
    "MOCK_SIMULATION_READ_ONLY_REASON",
    "TestConfigurationPagePort",
]
