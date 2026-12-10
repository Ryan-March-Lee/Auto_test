"""GUI 运行协调器：编排配置持久化、运行契约、仪器连接和测量 controller。

主窗口只负责窗口生命周期、页面注册和信号连接。配置读取、模板回退、双页草稿合并、
校验、回填与持久化由 :class:`ConfigurationEditingController` 负责；本协调器保留会话
兼容门禁，并委托最终化事务、仪器端口与 worker 管理器。配置保存与执行上下文创建是
两件事：保存只写配置，执行上下文只在“连接仪器”时创建。

协调器是 **Qt 表现层** 组件，但不接触任何具体控件：编辑控制器通过
:class:`TestConfigurationPagePort` 与 :class:`PowerConfigurationPagePort` 两个窄接口
与配置页交互，协调器通过注入的日志/告警/错误回调与窗口交互。两页的片段在本层合并成
唯一编辑草稿：测试配置页先写，独立电源页只覆盖自己负责的电源字段。

归属：presentation controller。它委托配置编辑控制器与正式运行最终化事务，并转接
application 用例（运行创建/加载、仪器端口生命周期），不读控件、不定义业务规则；
规则来源仍是 :mod:`application.run_service` 与 :mod:`domain.configuration.rules`；
正式配置文档由 :class:`application.configuration_authoring.ConfigurationAuthoringService`
生成（GUI 重构步骤 4），编辑控制器负责调用与保存。
"""

from __future__ import annotations

from pathlib import Path
from typing import (
    Any,
    Callable,
    Mapping,
)

from application.configuration_authoring import (
    ConfigurationAuthoringService,
    ConfigurationEditingDocument,
)
from application.gui_data_service import GuiDataService
from application.dto.measurement_results import MeasurementType
from application.dto.prepared_run import PreparedRun
from application.errors import ConfigurationError
from application.inputs.mock_scenario import load_mock_scenario
from application.mock_configuration_matcher import (
    MockConfigurationMatcher,
    is_mock_configuration_name,
)
from application.ports.configuration_snapshots import (
    ConfigurationSaveOutcome,
    ConfigurationSnapshot,
    ConfigurationSnapshotRepository,
)
from application.ports.stage_result_adoption import ExternalStageResultAdoptionPort
from application.run_service import RunNotResumable
from application.run_stages import stage_start_block_reason
from domain.run.models import TERMINAL_RUN_STATUSES
from domain.run.models import normalize_artifact_path

from .coordinator_factories import CoordinatorFactories
from .configuration_editor import ConfigurationEditor
from .configuration_editing import (
    MOCK_SIMULATION_READ_ONLY_REASON,
    ConfigurationEditingController,
    PowerConfigurationPagePort,
    TestConfigurationPagePort,
)
from .instrument_port_lifecycle import InstrumentPortManager
from .instrument_worker_manager import InstrumentWorkerManager
from .measurement_controller import MeasurementController
from .measurement_state import MeasurementKind, MeasurementStatus
from .realtime_buffer import RealtimeMeasurementBuffer
from .run_finalization import RunFinalizationTransaction
from .run_flow_state import RunFlowState
from .run_session_state import RunSessionState
from .simulated_run import SimulatedRunContext

_MEASUREMENT_KINDS = frozenset(
    {
        MeasurementKind.CABLE_LOSS,
        MeasurementKind.DRIVER_MAPPING,
        MeasurementKind.AMPLIFIER,
    }
)

#: Mock 数据包固定覆盖的正式测量类型；顺序与路径服务里的阶段索引一致。
_MOCK_MEASUREMENT_TYPES = (
    MeasurementType.CABLE_LOSS,
    MeasurementType.DRIVER_POWER_MAPPING,
    MeasurementType.AMPLIFIER,
)

def _configuration_semantics(config: Any) -> Any:
    """返回配置文档的语义快照，供“保存后是否复用运行上下文”比较。

    比较的是**重新编写后的正式文档**，而不是页面的键序、缩进或原始编辑形状：
    同一份语义经过 ``ConfigurationAuthoringService`` 再写一次必须稳定（保存流程本身
    也以它作为唯一写入口），因此 ``draft`` 与已保存文档仍可比较。无法按当前 schema
    编写（例如 1.0 只读文档）时返回 ``None``，调用方按“不可复用”处理，绝不把两份
    无法解释的文档当成相等。
    """
    if not isinstance(config, Mapping):
        return None
    try:
        return ConfigurationAuthoringService().author_document(
            ConfigurationEditingDocument.from_mapping(config)
        )
    except (TypeError, ValueError):
        # 无法按当前 schema 编写（例如 1.0 只读文档或字段形状已损坏）时语义不可判定；
        # 这只影响“是否复用上下文”，不影响已经成功的配置保存。
        return None


def _configurations_equivalent(left: Any, right: Any) -> bool:
    """两份配置是否语义相同；任一方无法编写时返回 ``False``。"""
    left_semantics = _configuration_semantics(left)
    if left_semantics is None:
        return False
    return left_semantics == _configuration_semantics(right)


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
        self._factories = factories
        self.paths = paths
        self.config_path = Path(config_path or self.paths.config_file)
        self.gui_data_service: GuiDataService = gui_data_service
        self._stage_result_adoption_factory = stage_result_adoption_factory
        self._simulated_run: SimulatedRunContext | None = None
        self.controller: MeasurementController = controller or MeasurementController(
            factories.measurement_workers(
                simulated_context_provider=self.current_simulated_run
            ),
            self.measurement_config_path,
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
        self.realtime_buffer = RealtimeMeasurementBuffer()
        self._log = log
        self._warn = warn
        self._error = error
        # Mock 场景与正式结果的只读路径服务只由组合根注入；协调器只按测量类型
        # 取路径，不 import 基础设施，也不把“是否装配数据服务”当作路径开关。
        self._mock_paths = mock_paths
        # 读取、模板回退、草稿合并、校验、持久化与错误状态归配置编辑控制器；运行仍归协调器。
        self._configuration_editing = ConfigurationEditingController(
            configuration_provider=lambda: self.gui_data_service.configuration,
            configuration_template=configuration_template,
            configuration_snapshots=configuration_snapshots,
            configuration_author=self._author_configuration_document,
            read_only_reason=lambda: ConfigurationAuthoringService().save_block_reason(
                ConfigurationEditingDocument.from_mapping(self.config)
            ),
            simulation_active=self.is_mock_mode,
            log=log,
            warn=warn,
            configuration_changed=lambda: self.run_status_changed(self.run_status_text()),
            configuration_persisted=self._on_configuration_persisted,
            configuration_loaded=self._on_named_configuration_loaded,
        )
        # 运行身份、pending 所有权和最终化标志集中持有；端口与 worker 分别由独立
        # 管理器唯一拥有。最终化事务只编排，协调器通过回调转接清理事实与页面反馈。
        self._run_session = RunSessionState()
        self._instrument_ports = InstrumentPortManager(log=log)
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
        # ``_mock_snapshot_name`` 是加载快照时的 Mock 身份入口；名称只是入口，
        # 仿真态由「Mock 身份 + 已提交的仿真上下文」两个事实共同表达，不做字符串
        # 相等判断。
        self._mock_snapshot_name: str | None = None
        self._state = RunFlowState.DEVICE_SELECTION
        self._finalization_settled_observers: list[Callable[[], None]] = []
        self._recovery_settled_observers: list[Callable[[], None]] = []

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

    # ---- 仪器 worker 兼容门面 ----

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

    # ---- Mock 仿真配置状态 ----

    def is_mock_mode(self) -> bool:
        """当前是否处于只读的 Mock/仿真会话（配置参数固定，不能真机连接）。"""
        return (
            self._mock_snapshot_name is not None
            or self._simulated_run is not None
        )

    def mock_configuration_name(self) -> str | None:
        """已加载的 Mock 快照显示名称；普通配置为 ``None``。"""
        return self._mock_snapshot_name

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

    def current_result_paths(self) -> Any:
        """当前作用域的结果目录服务：仿真运行返回仿真路径，正式运行返回真实路径。

        页面选文件与随后按显式路径加载必须指向同一个根；仿真运行不得让文件对话框
        打开真实 ``test_results/``。
        """
        if self._simulated_run is not None:
            return self._simulated_run.paths
        return self.paths

    def current_result_query(self) -> Any:
        """当前作用域的阶段结果查询：仿真运行只读仿真根，正式运行用固定数据服务。"""
        if self._simulated_run is not None:
            return self._simulated_run.results
        return self.gui_data_service.results

    def adopt_external_stage_result(
        self,
        stage: str,
        path: str,
        *,
        digest: Any,
        consumer: str,
    ) -> bool | None:
        """在当前已提交运行中采用显式选择的阶段结果；未连接时仅作只读预览。"""
        if self.prepared_run is None:
            return None
        manifest = self.prepared_run.run_repository.load_manifest(
            self.prepared_run.run_id
        )
        # 已结束运行仍可浏览/预览结果，但不能在终态 manifest 中新增阶段记录。
        if manifest.status in TERMINAL_RUN_STATUSES:
            return None
        factory = self._stage_result_adoption_factory
        if factory is None:
            raise RuntimeError("未注入外部阶段结果采用端口，不能修改运行阶段记录")
        # 结果目录随当前会话作用域变化（正式 / 仿真）；每次采用都按同一作用域装配端口，
        # 不能把启动时的真实结果目录固化进协调器。
        adopter = factory(self.current_result_paths())
        return adopter.adopt(
            self.prepared_run,
            stage,
            path,
            digest=digest,
            consumer=consumer,
        )

    def measurement_stage_start_reason(self, stage: str) -> str | None:
        """当前运行是否允许启动指定阶段；未绑定运行时不额外阻断。"""
        run = self.prepared_run
        if run is None:
            return None
        try:
            manifest = run.run_repository.load_manifest(run.run_id)
            return stage_start_block_reason(manifest, stage)
        except (OSError, ValueError, KeyError, TypeError) as error:
            return f"无法确认测量阶段状态：{error}"

    def measurement_session_ready(self) -> bool:
        """最终动作是否已交出可进入测量区的一致会话。

        正式运行与仿真运行都要求状态已提交为 ``CONNECTED``。只看见 ``CONNECTED``
        不够：一份尚未提交的 Mock 配置可能叠加在旧正式会话状态上，不能被误当成
        可进入测量区。
        """
        if self._simulated_run is not None:
            return self._state is RunFlowState.CONNECTED
        if self.is_mock_mode():
            return False
        return self._state is RunFlowState.CONNECTED

    def _formal_session_active(self) -> bool:
        """是否仍持有执行会话（运行、端口、待提交运行或正式状态）。

        仿真运行与正式运行共用 ``prepared_run``/``CONNECTED``，因此同样属于执行
        会话。加载 Mock 前必须先结束会话，否则旧端口/旧运行会与仿真状态并存，
        测量入口也无法判断该用哪一套契约。
        """
        return (
            self.prepared_run is not None
            or self.background_run is not None
            or self.instrument_ctrl is not None
            or self._pending_run is not None
            or self._simulated_run is not None
            or self._state
            in (
                RunFlowState.CONNECTED,
                RunFlowState.RECONNECT_REQUIRED,
                RunFlowState.FINALIZING,
                RunFlowState.MANUAL_CLEANUP_REQUIRED,
            )
        )

    def measurement_entry_message(self) -> str:
        """最终动作成功后的用户可见结论；仿真运行明确说明不连接真实仪器。"""
        if self._simulated_run is not None:
            return (
                f"仿真运行 {self._simulated_run.run_id} 已就绪：只从 readings.json "
                "读取仪器读数，不连接真实仪器"
            )
        return "所有仪器连接成功！"

    def resolve_measurement_session(self) -> Any:
        """统一会话入口：返回运行契约；不可用时提示并返回 ``None``。

        仿真运行与正式运行一样返回 ``PreparedRun``：页面不需要判断模式，端口读数
        来源由协调器持有的运行上下文决定。
        """
        if self.is_mock_mode() and self._simulated_run is None:
            self._error("Mock 仿真配置尚未进入仿真运行；请先点击“连接仪器”")
            return None
        return self.resolve_measurement_run()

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

    def _push_config_to_page(self) -> None:
        """让两页持有与协调器相同的配置对象。"""
        self._configuration_editing.push_config_to_pages()

    def _author_configuration_document(self, config: dict[str, Any]) -> dict[str, Any]:
        """把编辑草稿交给 application authoring 服务；控制器不导入配置业务实现。"""
        return ConfigurationAuthoringService().author_document(
            ConfigurationEditingDocument.from_mapping(config)
        )

    def _on_configuration_persisted(self) -> None:
        """配置持久化后的会话接口：只重新判断旧运行上下文能否复用。"""
        self._run_session.saved_configuration_pending = (
            self.prepared_run is not None
            and not _configurations_equivalent(
                getattr(self.prepared_run, "hardware_config", None), self.config
            )
        )

    def _on_named_configuration_loaded(self, mock_name: str | None) -> None:
        """命名快照加载后的会话接口：更新 Mock 身份，不创建运行。"""
        self._mock_snapshot_name = mock_name
        if mock_name is not None:
            self._set_state(RunFlowState.CONFIGURING)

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
        """在会话兼容性门禁通过后，委托编辑控制器加载命名快照。

        ``display_name`` 只用于识别 Mock 候选身份；真正的配置匹配与场景检查仍在
        “连接仪器”时完成。Mock 配置与执行会话严格互斥，测量期间也禁止替换草稿。
        仓储读取、深拷贝、投影、原子回填与错误状态均由编辑控制器负责。
        """
        self.last_load_error = None
        mock_name = (
            display_name.strip() if is_mock_configuration_name(display_name) else None
        )
        if self._simulated_run is not None:
            failure = ConfigurationError(
                "当前处于仿真运行；请先返回欢迎页结束会话，再加载配置快照"
            )
            self.last_load_error = failure
            self._log(f"加载配置失败: {failure}")
            self._warn("加载配置失败", str(failure))
            return False
        if mock_name is not None and self._formal_session_active():
            failure = ConfigurationError(
                "当前仍有正式执行会话；请先返回欢迎页结束会话，再加载 Mock 仿真配置"
            )
            self.last_load_error = failure
            self._log(f"加载配置失败: {failure}")
            self._warn("加载配置失败", str(failure))
            return False
        if self._refuse_while_measuring("加载配置失败"):
            self.last_load_error = RuntimeError("测量正在运行，不能加载配置")
            return False
        loaded = self._configuration_editing.load_named_configuration(
            path,
            mock_name=mock_name,
            prepare_projection=prepare_projection,
        )
        if loaded and self._mock_snapshot_name is not None:
            self._log(
                "已加载 Mock 仿真配置；点击“连接仪器”进入仿真运行，"
                "只在仿真数据根创建运行，不会打开 VISA 或改写正式结果目录"
            )
        return loaded

    # ---- 运行契约 ----

    def _reusable_run_context(self) -> Any | None:
        """返回语义一致且运行契约仍可用的后台上下文；没有时返回 ``None``。

        只比较配置语义不够：运行目录或冻结硬件快照可能已被删除、篡改。复用前必须
        经过应用层的快照校验（``hardware_connection_path()``），否则要到下一次连接
        才发现快照不可用，甚至让补偿面对一个无法证明可用的运行。
        """
        for run in (self.background_run, self.prepared_run):
            if run is None:
                continue
            frozen = getattr(run, "hardware_config", None)
            if not _configurations_equivalent(frozen, self.config):
                continue
            if self._run_context_is_usable(run):
                return run
        return None

    def _run_context_is_usable(self, run: Any) -> bool:
        """运行契约是否仍可解析；不可用时只记录原因，不抛出。"""
        resolver = getattr(run, "hardware_connection_path", None)
        if not callable(resolver):
            self._log(
                f"运行 {getattr(run, 'run_id', run)} 没有硬件快照解析入口；"
                "不将其视为可复用的后台上下文"
            )
            return False
        try:
            resolver()
        except (RunNotResumable, OSError, ValueError) as failure:
            self._log(
                f"运行 {getattr(run, 'run_id', run)} 的冻结快照不可用；"
                f"不将其视为可复用的后台上下文: {failure}"
            )
            return False
        return True

    def measurement_config_path(self) -> str:
        """返回硬件连接与测量应使用的配置路径。

        运行契约运行固定返回运行目录内冻结的 ``inputs/hardware_config.json``，并在
        返回前校验该快照仍然可用（存在、未被删除或篡改）。**尚未创建执行会话时明确失败**：
        没有运行就没有本次运行的仪器地址，回退到全局可变配置会让界面用与当前运行无关
        的地址连接硬件。

        执行会话契约不可用（未创建会话、快照缺失、被删除、校验失败，或对象没有校验入口）
        时直接抛出 :class:`RunNotResumable`。

        仿真运行没有真实硬件快照可解析：返回本次加载的配置路径仅作为页面命令的元数据，
        worker 不会读取它，也不会据此连接仪器。
        """
        if self._simulated_run is not None:
            # 仿真运行没有真实硬件快照可解析：路径只是页面命令的元数据，worker 不会
            # 读取它，也不会据此连接仪器。
            return str(self.config_path)
        run = self.prepared_run
        if run is None:
            raise RunNotResumable(
                "尚未创建执行会话，不能连接仪器；请先在“测试配置”页点击“连接仪器”"
            )
        resolver = getattr(run, "hardware_connection_path", None)
        if resolver is None:
            raise RunNotResumable(
                "当前执行会话契约不可用，不能连接仪器；请重新连接仪器"
            )
        return str(resolver())

    def resolve_measurement_run(self):
        """返回当前运行契约，供测量页面消费；不可用时提示并返回 ``None``。

        ``_pending_run`` 永远不在这里出现：待提交运行只有在最终化事务成功、端口
        同时提交后才会变成 ``prepared_run``。仿真运行与正式运行一样返回运行
        契约，端口读数来源由仿真上下文决定。
        """
        if self.is_mock_mode() and self._simulated_run is None:
            self._error(
                "当前为 Mock 仿真配置，尚未进入仿真运行；请先点击“连接仪器”"
            )
            return None
        if self.has_unreleased_ports() or self._state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            self._error(
                "存在未完成的仪器清理：请在现场确认仪器已断开后重试清理，"
                "清理完成前不能开始测量"
            )
            return None
        if self.prepared_run is None:
            self._error("尚未创建执行会话：请先在“测试配置”页点击“连接仪器”")
            return None
        if self.instrument_ctrl is None:
            self._error("请先重新连接仪器；上一次连接或测量结束后端口已安全释放")
            return None
        if self._state is not RunFlowState.CONNECTED:
            # 旧运行与旧端口都可能残留到新的配置会话：只有当前流程已连接，
            # 才允许把运行契约交给测量页，避免按上一次运行的冻结模式启动测量。
            self._error(
                "当前不在已连接的测量会话中；请先点击“连接仪器”后再开始测量"
            )
            return None
        try:
            self.measurement_config_path()
        except RunNotResumable as failure:
            self._error(str(failure))
            return None
        return self.prepared_run

    # ---- 放弃当前会话 ----

    def abandon_current_session(self) -> bool:
        return self._finalization.abandon_current_session()

    def _session_abandon_blocker(self) -> str | None:
        return self._finalization._session_abandon_blocker()

    def _refuse_session_abandon(self, reason: str) -> None:
        self._finalization._refuse_session_abandon(reason)

    def _forget_session_run_identity(self) -> None:
        """只清除内存中的会话运行绑定，不触碰磁盘上的运行目录。

        调用前必须已确认端口清理成功且没有未提交运行：这里不撤销、不删除任何
        运行，因此清除引用不会让“已保存但尚未提交”的运行失去所有者。模拟身份
        与正式运行一起清除，保证返回欢迎页后不会把 Mock 只读状态带进下一份配置。
        """
        self._run_session.clear_identity()
        self._simulated_run = None
        self._mock_snapshot_name = None

    # ---- 最终化事务 ----

    def finalize_configuration(self, bind_signals: Callable[[Any], Callable[[], None]] | None = None) -> bool:
        return self._finalization.finalize_configuration(bind_signals)

    def _enter_simulated_run(self) -> bool:
        """仿真运行的最终入口：规范化 → 校验 → 装配真实运行 → 提交上下文。

        本入口不保存 ``config.json``、不写命名配置快照、不启动 ``InstrumentWorker``、
        不调用 ``connect_instruments()``；仿真数据根、标记与端口全部由
        :func:`app.simulation_runtime.prepare_simulated_run` 装配。只有运行、端口与
        仿真上下文全部就绪后才一次性提交；任何失败都保持原状态，不留半提交运行。
        """
        if self._simulated_run is not None:
            self._log("当前已在仿真运行中；重复连接不会创建第二个运行")
            return False
        if self._measurement_is_active():
            self._refuse_while_measuring("无法进入仿真运行")
            return False
        if self.has_unreleased_ports() or self._state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self._warn(
                "无法进入仿真运行",
                "存在未完成的仪器清理；请在现场确认仪器已断开并重试清理后再进入",
            )
            return False
        if self._pending_run is not None or self._state is RunFlowState.FINALIZING:
            self._log("最终动作正在进行；完成或取消后才能进入仿真运行")
            return False
        if self._formal_session_active():
            message = "当前仍有执行会话；请先返回欢迎页再进入仿真运行"
            self._log(message)
            self._warn("无法进入仿真运行", message)
            return False
        snapshot_name = self._mock_snapshot_name
        if snapshot_name is None:
            self._log("未加载 Mock 配置，不能进入仿真运行")
            return False
        page = self.test_config_page
        if page is None or not self.validate_configuration():
            self._log("Mock 配置校验失败：未进入仿真运行")
            return False
        candidate: dict[str, Any] | None = None
        assembly = None
        try:
            candidate = ConfigurationAuthoringService().author_document(
                ConfigurationEditingDocument.from_mapping(self.config)
            )
            if self._mock_paths is None:
                raise ConfigurationError("未装配 Mock 数据路径服务，不能进入仿真运行")
            scenarios = tuple(
                load_mock_scenario(
                    self._mock_paths.require_scenario_path_for(kind.value),
                    expected_measurement_type=kind,
                )
                for kind in _MOCK_MEASUREMENT_TYPES
            )
            match = MockConfigurationMatcher(scenarios).match(
                snapshot_name, candidate
            )
            assembly = self._factories.simulation_preparation.prepare(
                candidate,
                match,
                mock_paths=self._mock_paths,
                paths=self.paths,
            )
        except (ConfigurationError, OSError, RuntimeError, TypeError, ValueError, KeyError) as failure:
            self._log(f"无法进入仿真运行: {failure}")
            self._warn(
                "无法进入仿真运行",
                f"Mock 配置或仿真数据不可用，未创建运行: {failure}",
            )
            return False
        return self._commit_simulated_run(assembly, candidate)

    def _commit_simulated_run(self, assembly: Any, candidate: dict[str, Any]) -> bool:
        """提交一次已装配的仿真运行；任一失败都回滚到进入前的会话。

        提交分两段：先接管端口，再发布运行身份与页面展示。发布段依赖页面回调
        （只读原因、状态文案），它们可能失败；此时必须关闭已接管的端口、撤销本次
        新建运行并恢复原配置，绝不留下“端口已接管、运行未提交”的半提交状态。
        清理不完整时进入人工清理，而不是只写一条日志就允许继续。
        """
        if assembly is None or candidate is None:
            self._log("仿真运行装配结果缺失；未提交")
            return False
        # 快照必须先于端口创建：状态不可记录时还没有资源需要接管或关闭。
        try:
            snapshot = self._capture_simulated_commit_state()
        except (AttributeError, RuntimeError, TypeError, ValueError) as failure:
            if not self._discard_simulated_assembly(assembly):
                self._enter_manual_cleanup("仿真运行提交前快照失败且清理未完成")
            self._log(f"记录仿真运行提交前状态失败: {failure}")
            self._warn("无法进入仿真运行", f"提交前状态不可记录: {failure}")
            return False
        try:
            context = SimulatedRunContext.from_assembly(
                assembly, port_factory=self._factories.simulation_port
            )
        except (ConfigurationError, OSError, RuntimeError, TypeError, ValueError) as failure:
            if not self._discard_simulated_assembly(assembly):
                self._enter_manual_cleanup("仿真运行上下文不可用且清理未完成")
            self._log(f"构建仿真运行上下文失败: {failure}")
            self._warn("无法进入仿真运行", f"仿真端口不可用: {failure}")
            return False
        if not self.accept_instrument_controller(context.port):
            discarded = self._discard_simulated_assembly(assembly)
            self._log("仿真端口交接失败；本次运行未提交")
            if not discarded or self.has_unreleased_ports():
                self._enter_manual_cleanup("仿真端口交接失败且清理未完成")
            return False
        try:
            if self.has_pending_run():
                self._run_session.commit_pending()
            else:
                self.prepared_run = assembly.prepared_run
                self.background_run = assembly.prepared_run
            self._run_session.saved_configuration_pending = False
            self._run_session.finish_reconnect()
            self.connection_cancelling = False
            self._simulated_run = context
            self.config = candidate
            self._push_config_to_page()
            self._sync_page_read_only()
            self._set_state(RunFlowState.CONNECTED)
            self.run_status_changed(self.run_status_text())
        except Exception as failure:  # noqa: BLE001 - 提交必须整体成功或整体回滚
            self._rollback_simulated_commit(snapshot, assembly, failure)
            return False
        self._log(
            f"已进入仿真运行 {context.run_id}；运行目录: "
            f"{self.prepared_run.run_directory}；冻结读数 "
            f"{len(context.readings)} 个阶段，不连接真实仪器"
        )
        return True

    def _capture_simulated_commit_state(self) -> dict[str, Any]:
        """记录提交前的会话身份、配置与页面副本，供发布失败时原样恢复。"""
        return {
            **self._run_session.capture_identity(),
            "simulated_run": self._simulated_run,
            "config": self.config,
            "state": self._state,
            "page_configs": tuple(
                (page, getattr(page, "config", None))
                for page in (self.test_config_page, self.power_page)
            ),
        }

    def _rollback_simulated_commit(
        self, snapshot: Mapping[str, Any], assembly: Any, failure: BaseException
    ) -> None:
        """恢复提交前状态并撤销未提交运行；清理不完整时转入人工清理。

        这里不再调用页面的 ``set_run_status``/``set_read_only`` 等可能正是失败来源的
        回调：状态字段直接恢复到提交前，运行状态文案只做一次尽力刷新。页面配置副本
        必须恢复，否则失败后界面会继续持有一份从未提交的仿真配置。
        """
        self._run_session.restore_identity(snapshot)
        self._simulated_run = snapshot["simulated_run"]
        self.config = snapshot["config"]
        for page, page_config in snapshot["page_configs"]:
            if page is None:
                continue
            try:
                page.config = page_config
            except (AttributeError, RuntimeError, TypeError, ValueError) as restore_failure:
                self._log(f"恢复页面配置副本失败: {restore_failure}")
        self._state = snapshot["state"]
        released = self.release_instrument_port()
        discarded = self._discard_simulated_assembly(assembly)
        if not released or not discarded or self.has_unreleased_ports():
            self._enter_manual_cleanup("仿真运行提交失败且清理未完成")
        else:
            self._refresh_run_status_safely()
        self._log(f"仿真运行提交失败，已回滚到进入前状态: {failure}")
        self._warn(
            "无法进入仿真运行",
            f"运行未提交，界面已恢复到进入前状态: {failure}",
        )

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

    def _finalize_simulated_run(self) -> bool:
        """仿真运行的重连入口：只按同一份冻结读数重建端口，不创建运行。"""
        context = self._simulated_run
        if context is None:
            return False
        if self._state is RunFlowState.CONNECTED and self.instrument_ctrl is not None:
            self._log("当前已在仿真运行中；重复连接不会创建第二个运行")
            return False
        if not self._should_reconnect():
            self._log("仿真运行当前不在可重连状态；请返回欢迎页重新进入")
            return False
        try:
            rebuilt = context.with_new_port()
        except (ConfigurationError, OSError, RuntimeError, TypeError, ValueError) as failure:
            self._log(f"重建仿真端口失败: {failure}")
            self._warn("仿真重连失败", str(failure))
            return False
        if not self.accept_instrument_controller(rebuilt.port):
            self._log("仿真端口重建后交接失败")
            if self.has_unreleased_ports():
                self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            else:
                self._set_state(RunFlowState.RECONNECT_REQUIRED)
            return False
        self._simulated_run = rebuilt
        self._run_session.finish_reconnect()
        self._set_state(RunFlowState.CONNECTED)
        self.run_status_changed(self.run_status_text())
        self._log(
            f"已用同一份冻结读数重建仿真端口: {rebuilt.run_id}；未创建新运行"
        )
        return True

    def _discard_simulated_assembly(self, assembly: Any) -> bool:
        """撤销一次未提交的仿真运行；返回运行目录与草稿是否都已清理。

        失败必须可见并阻断后续事务：调用方据此进入人工清理，而不是把残留运行当成
        “本次只是没进入”。补偿异常只记录，不覆盖最初的装配/提交失败。
        """
        try:
            outcome = self._factories.simulation_discard.discard(assembly)
        except (ConfigurationError, OSError, RuntimeError, TypeError, ValueError) as failure:
            self._log(f"撤销仿真运行失败: {failure}")
            self._warn(
                "仿真运行清理失败",
                "本次未提交的仿真运行目录可能仍存在；请人工检查仿真数据根",
            )
            return False
        if not outcome.ok:
            self._log(outcome.describe())
            self._warn(
                "仿真运行清理失败",
                outcome.describe() + "；请人工检查仿真数据根后再继续",
            )
            return False
        return True

    def prepare_pending_run(self) -> Any:
        return self._finalization.prepare_pending_run()

    def _save_configuration_for_finalize(self) -> bool:
        return self._finalization._save_configuration_for_finalize()

    def _release_previous_port_for_finalize(self) -> bool:
        return self._finalization._release_previous_port_for_finalize()

    def _stage_pending_run(self, run: Any, *, created_here: bool) -> None:
        self._finalization._stage_pending_run(run, created_here=created_here)

    def _freeze_pending_run(self) -> tuple[Any, bool]:
        return self._finalization._freeze_pending_run()

    def can_reconnect_current_run(self) -> bool:
        return self._finalization.can_reconnect_current_run()

    def _should_reconnect(self) -> bool:
        return self._finalization._should_reconnect()

    def _start_reconnect(self, bind_signals: Callable[[Any], Callable[[], None]] | None = None) -> bool:
        return self._finalization._start_reconnect(bind_signals)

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
        if self._adopt_worker_unreleased_port():
            self._require_manual_cleanup(reason)

    def _on_measurement_worker_thread_finished(self) -> None:
        if self._adopt_worker_unreleased_port():
            self._require_manual_cleanup("测量线程结束但仪器端口仍未确认关闭")

    def _adopt_worker_unreleased_port(self) -> bool:
        """收管 worker 自行关闭未确认的端口；返回是否收管了新端口。"""
        connection_adopted = self._instrument_workers.adopt_worker_port(self.instrument_worker)
        recovery_adopted = self._instrument_workers.adopt_worker_port(
            self.instrument_recovery_worker
        )
        measurement_worker = getattr(self.controller, "current_worker", None)
        measurement_adopted = self._adopt_worker_port(measurement_worker)
        return connection_adopted or recovery_adopted or measurement_adopted

    def has_pending_run(self) -> bool:
        return self._finalization.has_pending_run()

    def abandon_pending_run(self) -> bool:
        return self._finalization.abandon_pending_run()

    def _compensate_pending_run(self) -> bool:
        return self._finalization._compensate_pending_run()

    def _discard_pending_run(self, pending: Any) -> None:
        self._finalization._discard_pending_run(pending)

    def load_prepared_run(self, run_id: str) -> PreparedRun | None:
        """配置阶段：重新打开已有执行会话，不依赖 GUI 内存中的配置。"""
        if self._simulated_run is not None:
            message = (
                "当前处于仿真运行；请先返回欢迎页结束会话，再重新打开运行"
            )
            self._log(message)
            self._warn("重新打开执行会话失败", message)
            return None
        if self._refuse_while_measuring("重新打开执行会话失败"):
            return None
        try:
            prepared = self._factories.run_preparation.load(
                run_id, config_path=Path(self.config_path)
            )
        except Exception as failure:  # noqa: BLE001 - 加载失败必须留在界面，当前运行不变
            self._log(f"重新打开执行会话失败: {failure}")
            self._warn("重新打开执行会话失败", str(failure))
            return None
        # 两阶段提交：配置页回填成功前不切换当前运行、不释放旧端口、不更新状态。
        if not self.apply_run_configuration(prepared):
            self._log(
                f"重新打开执行会话 {prepared.run_id} 失败: 配置页回填失败；"
                "当前会话保持不变"
            )
            self._warn(
                "重新打开执行会话失败",
                "配置页回填失败，运行未切换；请检查运行快照后重试",
            )
            return None
        if not self.release_instrument_for_new_run():
            self._log(
                f"重新打开执行会话 {prepared.run_id} 未生效: "
                "上一次连接的仪器未能安全释放；当前会话保持不变"
            )
            self._warn(
                "重新打开执行会话未生效",
                "上一次连接的仪器未能完成安全清理；请在现场确认仪器已断开后重试",
            )
            return None
        self.prepared_run = prepared
        # 重新打开的执行上下文同时成为最新的后台候选：随后连接未变化配置时复用同一会话。
        self.background_run = prepared
        # 打开的是运行目录里的冻结快照，与内存草稿不存在“已保存但未建上下文”的差异。
        self._run_session.saved_configuration_pending = False
        # 打开的执行会话还没有端口：用户需要走“重新连接仪器”。
        self._set_state(RunFlowState.RECONNECT_REQUIRED)
        self._log(
            f"已重新打开执行会话 {prepared.run_id}，运行目录: {prepared.run_directory}"
        )
        return prepared

    def apply_run_configuration(self, prepared: Any) -> bool:
        """把已冻结运行配置深拷贝并同步到配置页；返回是否回填成功。"""
        return self._configuration_editing.apply_run_configuration(prepared)

    def run_status_text(self) -> str:
        if self.instrument_recovery_in_progress():
            return "当前执行: 正在恢复仪器连接并清理…"
        if self._state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            return "当前执行: 仪器清理未完成；通信正常可重试清理，掉线可恢复连接并清理"
        if self._simulated_run is not None:
            suffix = (
                "（端口已释放，需重连仿真运行）"
                if self._state is RunFlowState.RECONNECT_REQUIRED
                else "（不连接真实仪器）"
            )
            return f"当前执行: 仿真运行 {self._simulated_run.run_id} {suffix}"
        if self._mock_snapshot_name is not None:
            return f"当前执行: 未连接（Mock 仿真配置 {self._mock_snapshot_name}）"
        run = self.prepared_run
        run_id = getattr(run, "run_id", None) if run is not None else None
        return "当前执行: 未连接" if run_id is None else "当前执行会话已就绪"

    def run_status_changed(self, text: str) -> None:
        """把运行状态写进配置页；窗口可覆盖此方法改变展示位置。"""
        page = self.test_config_page
        if page is not None:
            page.set_run_status(text)

    def amplifier_driver_mode(self) -> bool:
        """返回当前驱动模式；优先使用已冻结执行上下文，连接前回退到配置页。"""
        run = self.prepared_run
        if run is not None:
            configuration = getattr(run, "configuration", None)
            plan = getattr(configuration, "test_plan", None)
            if plan is not None:
                return bool(getattr(plan, "driver_enabled", False))
        page = self.test_config_page
        if page is not None:
            return bool(page.driver_mode_requested())
        return False

    # ---- 自动归档结果的定位（供测量日志与“打开结果目录/报告”） ----

    def current_run_id(self) -> str | None:
        """当前运行 ID；纯查询，不检查仪器连接、不弹窗。

        归档展示只做“属于哪个运行”的文案与按钮判断，因此不能复用
        :meth:`resolve_measurement_run`——它会因为未连接仪器而弹错误对话框。
        """
        run = self.prepared_run
        run_id = getattr(run, "run_id", None)
        return run_id if isinstance(run_id, str) and run_id.strip() else None

    def archival_location(
        self, run_id: str, relative_path: str | None = None
    ) -> str | None:
        """返回归档结果的本地位置：默认运行目录，给定产物相对路径时返回该文件。

        只服务运行日志定位与“打开结果目录/测试报告”这类展示动作：运行必须与当前
        运行一致，相对路径必须是归档契约里的运行目录内产物路径。本方法不读取文件
        内容、不判断产物是否可用；产物状态由归档服务与 manifest 决定。
        """
        run = self.prepared_run
        if run is None or getattr(run, "run_id", None) != run_id:
            self._log(
                f"归档结果属于运行 {run_id}，当前运行不是它；请在“历史运行”页查看"
            )
            return None
        directory = getattr(run, "run_directory", None)
        if directory is None or not str(directory).strip():
            self._log(f"运行 {run_id} 没有可定位的运行目录")
            return None
        base = Path(str(directory))
        if relative_path is None:
            return str(base)
        try:
            normalized = normalize_artifact_path(relative_path)
        except ValueError as error:
            self._log(f"归档产物路径不合法: {error}")
            return None
        return str(base.joinpath(*normalized.split("/")))

    # ---- 仪器连接与端口生命周期 ----

    def _test_config_page_is_dirty(self) -> bool:
        """配置页是否有尚未冻结为运行的修改；只用于给用户一条日志提示。

        连接仪器一律使用当前运行的冻结快照（步骤 5），因此界面上的改动不会生效。
        这里不做阻断：是否需要先重建运行由用户按现场情况决定，但“改动被忽略”必须
        在日志里说出来，不能静默。``is_dirty()`` 只是控件值与基线的比较，不吞异常：
        它抛错说明配置页状态已坏，应当在连接前暴露，而不是被这条提示掩盖。
        """
        return self._configuration_editing.is_dirty()

    def connect_instruments(
        self, bind_signals: Callable[[Any], Callable[[], None]] | None = None
    ) -> bool:
        """重新连接当前已提交运行的快捷入口；返回是否已启动。

        这是“运行保留但端口丢失”后的重连动作：不保存配置、不创建新运行，只使用
        现有运行快照打开仪器。没有运行（或运行快照不可用）时不打开任何设备，而是
        明确失败。``bind_signals`` 由窗口提供，在 worker 启动前连接窗口自身的 Qt 槽。
        """
        if self._refuse_while_measuring("仪器连接失败"):
            return False
        if self._simulated_run is not None:
            message = (
                "当前为仿真运行；不会连接真实仪器。"
                "端口释放后请点击“连接仪器”重建仿真端口，不会创建新运行"
            )
            self._log(message)
            self._warn("仪器连接失败", message)
            return False
        if self.is_mock_mode():
            message = "当前为 Mock 仿真配置；不会连接真实仪器"
            self._log(message)
            self._warn("仪器连接失败", message)
            return False
        run = self.prepared_run
        if run is None:
            self._log(
                "无法连接仪器: 尚未创建执行会话；请先在“测试配置”页点击“连接仪器”"
            )
            self._warn(
                "仪器连接失败", "尚未创建执行会话：请先在“测试配置”页点击“连接仪器”"
            )
            return False
        if self.instrument_ctrl is not None:
            self._log("当前已有连接的仪器端口；请先完成或取消当前连接流程再重新连接")
            return False
        if self._state is RunFlowState.FINALIZING:
            self._log("最终动作正在进行，忽略重复连接")
            return False
        return self._finalization.reconnect_current_run(bind_signals)

    def _start_connection_worker(
        self,
        run: Any,
        bind_signals: Callable[[Any], Callable[[], None]] | None = None,
    ) -> bool:
        """事务步骤：按指定运行启动连接 worker；不提交运行或端口。

        运行必须是已经冻结的运行契约（最终化时是 ``_pending_run``，重连时是
        ``prepared_run``）。这里只做前置校验和 worker 启动；成功提交、失败补偿由
        :meth:`commit_finalization` / :meth:`_abort_finalization` 负责。
        """
        if not self._instrument_workers.prepare_connection():
            return False
        if self.has_unreleased_ports() or self._state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self._warn(
                "仪器连接失败",
                "存在未完成的仪器清理；请在现场确认仪器已断开并重试清理后再连接",
            )
            return False
        if run is None:
            self._log(
                "无法连接仪器: 尚未创建执行会话；请先在“测试配置”页点击“连接仪器”"
            )
            self._warn(
                "仪器连接失败", "尚未创建执行会话：请先在“测试配置”页点击“连接仪器”"
            )
            return False
        self._log(
            f"使用已冻结的运行配置连接仪器: {getattr(run, 'run_id', run)}"
        )
        if self._test_config_page_is_dirty():
            self._log(
                "注意：测试配置页存在尚未连接使用的修改；本次连接仍使用执行会话 "
                f"{getattr(run, 'run_id', run)} 的冻结快照，"
                "若要应用修改请重新点击“连接仪器”"
            )
        try:
            # 只做前置校验：拿不到可用快照就在启动 worker 前失败；端口本身由
            # connect_instruments() 装配，并按同一份快照再校验一次（幂等）。
            resolver = getattr(run, "hardware_connection_path", None)
            if resolver is None:
                raise RunNotResumable(
                    "当前执行会话契约不可用，不能连接仪器；请重新连接仪器"
                )
            str(resolver())
        except RunNotResumable as failure:
            self._log(f"无法连接仪器: {failure}")
            self._warn("仪器连接失败", str(failure))
            return False
        return self._instrument_workers.start_connection(run, bind_signals)

    def accept_instrument_controller(self, controller: Any, *, run: Any = None) -> bool:
        """验证并提交一个新端口；不负责释放旧端口或提交运行。

        旧端口必须先由最终化事务的释放步骤处理。这里只有在测量 controller 接受
        端口后才把引用交给协调器；注入失败时关闭刚拿到的端口，避免泄漏。
        """
        if controller is None:
            self._log("仪器连接没有返回端口")
            return False
        source_run = self.prepared_run if run is None else run
        if self.instrument_ctrl is not None:
            self._log("端口交接前仍持有旧端口；拒绝覆盖，请先释放旧端口")
            # 新端口已由连接线程打开：不接管就必须关闭，不能让它泄漏。
            self._close_and_record(controller, run=source_run)
            return False
        try:
            self.controller.set_measurement_port(controller)
        except RuntimeError as failure:
            self._log(f"注入测量端口失败: {failure}")
            self._close_and_record(controller, run=source_run)
            return False
        if not self._instrument_ports.install_port(controller, run=source_run):
            self._close_and_record(controller, run=source_run)
            return False
        return True

    def release_instrument_port(self) -> bool:
        """释放当前端口；已连接运行随结果进入需重连或人工清理。"""
        if self._measurement_is_active():
            self._log("测量线程尚未收尾，保留仪器端口")
            return False
        port = self._instrument_ports.take_current_port()
        if port is None:
            return True
        self._detach_measurement_port()
        released = self._close_and_record(port)
        if self._state is RunFlowState.CONNECTED:
            self._set_state(
                RunFlowState.RECONNECT_REQUIRED if released else RunFlowState.MANUAL_CLEANUP_REQUIRED
            )
        return released

    def release_instrument_for_new_run(self) -> bool:
        """切换运行前释放已连接端口；失败时保留未决引用并返回 ``False``。"""
        if self._measurement_is_active():
            self._log("测量线程尚未收尾，保留仪器端口")
            return False
        port = self._instrument_ports.take_current_port()
        if port is None:
            return True
        self._detach_measurement_port()
        if not self._close_and_record(port):
            return False
        self._log("已释放上一次连接的仪器端口；请重新连接仪器")
        return True

    def _detach_measurement_port(self) -> None:
        """让 controller 不再持有已释放的端口。

        端口关闭后会话不能再用；如果 controller 继续保存这个引用，下一阶段会把已
        关闭的会话注入 worker。测量仍在运行时无法替换引用（worker 正在使用），此时
        保留引用由线程结束后的收尾负责。
        """
        try:
            self.controller.set_measurement_port(None)
        except RuntimeError:
            self._log("测量运行中，暂不解除已释放端口的引用")

    def release_port_after_measurement(self) -> bool:
        """测量线程结束后按阶段结果决定复用还是关闭端口。

        成功完成（``COMPLETED``）的阶段在确认 RF 与供电关闭后保留同一端口供下一
        阶段复用；取消、异常、急停或阶段结算失败都关闭端口，运行保留但标记需重新
        连接。清理失败进入 ``MANUAL_CLEANUP_REQUIRED``，不会静默复用未确认安全的
        会话。
        """
        state = getattr(self.controller, "state", None)
        if getattr(state, "kind", None) not in _MEASUREMENT_KINDS:
            return True
        if getattr(state, "status", None) is MeasurementStatus.COMPLETED:
            return self._settle_port_after_stage()
        return self._close_port_after_stage()

    def _on_stage_start_failed(self, reason: str) -> None:
        """阶段在 worker 创建前失败：按异常阶段关闭端口。

        这条路径没有 worker 线程，因此不会有 ``thread_finished``；只把 controller 标成
        失败会让协调器继续持有未确认安全的端口，下一阶段还会把它当成可复用端口。
        协调器是端口所有者，必须自己完成关闭并进入需重连/人工处理。
        """
        self._log(f"阶段启动失败，按异常阶段收尾仪器端口: {reason}")
        self.release_port_after_measurement()

    def _settle_port_after_stage(self) -> bool:
        """成功阶段：结算端口并保留引用；无法确认安全时退化为完整关闭。"""
        settled = self._instrument_ports.settle_current_port()
        if settled is None:
            return self._close_port_after_stage()
        return settled

    def _close_port_after_stage(self) -> bool:
        """异常阶段：关闭端口；运行保留时进入需重连，清理失败进入人工处理。"""
        released = self.release_instrument_port()
        if not released:
            self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
        elif self.prepared_run is not None:
            self._set_state(RunFlowState.RECONNECT_REQUIRED)
        return released

    def _close_and_record(self, port: Any, *, run: Any = None) -> bool:
        """委托管理器关闭端口；协调器仍决定失败后的运行状态与补偿。"""
        return self._instrument_ports.close_port(port, run=run)

    def _remember_unreleased_port(self, port: Any, *, run: Any = None) -> None:
        if run is None:
            run = self.prepared_run if self.prepared_run is not None else self._pending_run
        self._instrument_ports.remember_unreleased_port(port, run=run)

    def _forget_unreleased_port(self, port: Any) -> None:
        self._instrument_ports.forget_unreleased_port(port)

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
        """按当前运行的冻结快照重建会话，并在新会话上完成安全清理。

        这是与“重试清理”显式分开的恢复入口：旧 VISA 会话失效后，继续向旧端口发送
        关闭命令没有意义。新会话确认安全之前不清除旧未决引用，也不提交端口或恢复
        测量；成功后才解除阻断并保留当前运行。
        """
        if self._state is not RunFlowState.MANUAL_CLEANUP_REQUIRED or not self.has_unreleased_ports():
            self._log("当前没有需要恢复连接的未决仪器清理")
            return False
        if self._refuse_while_measuring("恢复仪器连接失败"):
            return False
        if self.instrument_worker is not None or self.instrument_worker_running():
            self._warn("恢复仪器连接失败", "仪器线程仍在运行或尚未收尾；请等待当前操作结束后重试")
            return False
        run, unambiguous = self._instrument_ports.recovery_run_candidate()
        if run is None or not unambiguous:
            self._warn(
                "恢复仪器连接失败",
                "未决端口没有唯一且明确的冻结运行来源；请先重试清理或人工确认设备身份",
            )
            return False
        if not self._instrument_workers.start_recovery(run):
            return False
        self.run_status_changed(self.run_status_text())
        return True

    def _on_instrument_recovery_finished(self, recovery_error: str, recovered_run: Any) -> None:
        """真实线程退出后应用恢复事实，并通知窗口解除恢复中的展示状态。"""
        try:
            self._apply_instrument_recovery_finished(recovery_error, recovered_run)
        finally:
            self._notify_instrument_recovery_settled()

    def _apply_instrument_recovery_finished(self, recovery_error: str, recovered_run: Any) -> None:
        """接收恢复 worker 的清理事实；运行状态与 pending 补偿仍由协调器决定。"""
        if recovery_error:
            self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self._log("恢复仪器连接后仍未完成清理: " + recovery_error)
            self._warn("恢复仪器连接失败", recovery_error)
            self.run_status_changed(self.run_status_text())
            return
        # 同一冻结运行的新会话已确认安全；旧 transport 释放失败不再改判未知。
        # 其他运行或来源不明的端口不在此处清除。
        if not self._instrument_ports.release_stale_ports_after_recovery(recovered_run):
            self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self._warn(
                "恢复仪器连接失败",
                "仍有未决端口不属于本次验证的冻结运行；已保留清理阻断",
            )
            self.run_status_changed(self.run_status_text())
            return
        if not self.abandon_pending_run():
            self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self.run_status_changed(self.run_status_text())
            return
        self._set_state(
            RunFlowState.RECONNECT_REQUIRED
            if self.prepared_run is not None
            else RunFlowState.CONFIGURING
        )
        self._log("仪器连接已恢复并完成安全清理；当前运行保留，未恢复测量")
        self.run_status_changed(self.run_status_text())

    def retry_unreleased_ports(self) -> bool:
        """重试未决端口清理；返回是否已全部清理完成。"""
        if self.instrument_worker_running():
            return False
        if not self.has_unreleased_ports() and self._pending_run is None:
            return self._state is not RunFlowState.MANUAL_CLEANUP_REQUIRED
        cleaned = self._instrument_ports.retry_unreleased_ports()
        if cleaned and self._state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            if not self.abandon_pending_run():
                return False
            if self.prepared_run is not None:
                self._set_state(RunFlowState.RECONNECT_REQUIRED)
            else:
                self._set_state(RunFlowState.CONFIGURING)
        return cleaned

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
        """worker 只报告事实；是否补偿最终化由当前运行状态决定。"""
        if self._state is RunFlowState.FINALIZING:
            reason = "用户取消连接" if self.connection_cancelling else "连接线程结束但未报告终态"
            self._abort_finalization(reason)
            self._notify_finalization_settled()

    def _cleanup_connection_worker(self, worker, *, report_unreported: bool = False, thread_exited: bool = False) -> bool:
        """迁移期兼容入口；线程、binding 与清理状态唯一由 worker 管理器持有。"""
        return self._instrument_workers.cleanup_connection(
            worker, report_unreported=report_unreported, thread_exited=thread_exited
        )

    def _adopt_worker_port(self, worker) -> bool:
        """只收管指定 worker 的未确认端口，避免旧 worker 误取新 worker 的资源。"""
        port = vars(worker).get("unreleased_port") if worker is not None else None
        if port is None:
            return False
        self._remember_unreleased_port(port, run=getattr(worker, "prepared_run", None))
        worker.unreleased_port = None
        self._log("工作线程未能确认关闭仪器端口；已登记为未决清理")
        return True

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
