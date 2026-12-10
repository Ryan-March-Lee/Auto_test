"""GUI 运行协调器：持有配置状态、运行契约、仪器连接和测量 controller。

主窗口只负责窗口生命周期、页面注册和信号连接；配置读写、命名配置快照、执行上下文
冻结、仪器连接以及端口清理都在这里完成。配置保存与执行上下文创建是两件事：保存只写
配置，执行上下文只在“连接仪器”时创建。

协调器是 **Qt 表现层** 组件，但不接触任何具体控件：它只通过
:class:`TestConfigurationPagePort` 与 :class:`PowerConfigurationPagePort` 两个窄接口
（校验、组装、回填、运行状态、驱动模式）与两个配置页交互，并通过注入的日志/告警/
错误回调与窗口交互。这样它既不需要知道控件名字，也可以用纯 Python 替身单独测试。
两页的片段在本层合并成唯一编辑草稿：测试配置页先写，独立电源页只覆盖自己负责的电源字段。

归属：presentation controller。它持有呈现层配置状态并
编排 application 用例（配置保存、运行创建/加载、仪器端口生命周期），不读控件、不定义业务规则；
规则来源仍是 :mod:`application.run_service` 与 :mod:`domain.configuration.rules`；
正式配置文档由 :class:`application.configuration_authoring.ConfigurationAuthoringService`
生成（GUI 重构步骤 4），协调器只负责调用与保存。
"""

from __future__ import annotations

import copy
from enum import Enum
from pathlib import Path
from typing import (
    Any,
    Callable,
    Iterable,
    Mapping,
    Protocol,
    runtime_checkable,
)

from PySide6.QtCore import QObject

from application.configuration_authoring import (
    ConfigurationAuthoringService,
    ConfigurationEditingDocument,
)
from application.gui_data_service import GuiDataService
from application.dto.configuration_snapshots import validate_configuration_name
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
from application.run_service import (
    RunNotDiscardable,
    RunNotResumable,
    discard_unstarted_run,
)
from application.run_stages import stage_start_block_reason
from domain.run.models import TERMINAL_RUN_STATUSES
from domain.run.models import normalize_artifact_path

from .coordinator_factories import CoordinatorFactories
from .config_projection import ConfigBackfillError
from .configuration_editor import ConfigurationEditor, apply_config_to_pages
from .measurement_controller import MeasurementController
from .measurement_state import MeasurementKind, MeasurementStatus
from .realtime_buffer import RealtimeMeasurementBuffer
from .simulated_run import SimulatedRunContext
from .worker_lifecycle import WorkerLifecycleCoordinator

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

#: Mock 配置在加载后到会话结束前保持只读；文案只说展示事实，不做业务判断。
MOCK_SIMULATION_READ_ONLY_REASON = (
    "Mock 仿真配置：参数固定只读，不能保存配置或连接真实仪器；"
    "点击“连接仪器”进入仿真运行"
)

_TEST_CONFIG_PAGE_MEMBERS = (
    "validate",
    "build_config",
    "apply_config",
    "set_run_status",
    "driver_mode_requested",
)

_POWER_PAGE_MEMBERS = (
    "validate",
    "build_config",
    "apply_config",
)


class RunFlowState(str, Enum):
    """运行流程状态；只由协调器写入，页面只渲染状态文案。

    ``FINALIZING`` 覆盖“待提交运行已冻结、正在做只读连接检查”的完整窗口。连接
    失败时不会退化成“运行已提交但没有端口”：协调器要么把 ``_pending_run`` 与
    新端口一起提交为 ``CONNECTED``，要么补偿 ``_pending_run`` 并回到
    ``RECONNECT_REQUIRED``/``CONFIGURING``；补偿或清理失败则停在
    ``MANUAL_CLEANUP_REQUIRED``，阻止新的最终动作与测量。

    旧 UI 回放的独立模拟状态已删除：仿真运行与正式运行共用 ``CONNECTED``，
    由协调器持有的仿真上下文决定端口读数来源。
    """

    DEVICE_SELECTION = "device_selection"
    CONFIGURING = "configuring"
    FINALIZING = "finalizing"
    CONNECTED = "connected"
    RECONNECT_REQUIRED = "reconnect_required"
    MANUAL_CLEANUP_REQUIRED = "manual_cleanup_required"


@runtime_checkable
class TestConfigurationPagePort(Protocol):
    """配置页必须向协调器提供的窄接口。

    协调器只依赖这五个能力，不读取任何控件；页面内部如何布局、控件叫什么名字与
    协调器无关。
    """

    def validate(self) -> bool:
        """校验当前表单；返回是否可以通过。"""

    def build_config(self, base: Any = None) -> dict[str, Any]:
        """按当前控件值组装配置，``base`` 为组装基线。"""

    def apply_config(self, config: dict[str, Any]) -> None:
        """把冻结配置回填到控件；失败时抛出 ``ConfigBackfillError``。"""

    def set_run_status(self, text: str) -> None:
        """显示当前运行状态文本。"""

    def driver_mode_requested(self) -> bool:
        """返回用户当前选择的驱动功放模式。"""


@runtime_checkable
class PowerConfigurationPagePort(Protocol):
    """独立电源页向协调器提供的窄接口。

    页面只提交/接收电源片段；整份编辑文档仍由协调器合并并保存，页面不持有
    另一页的实例，也不拥有自己的保存文件。
    """

    def validate(self) -> bool:
        """校验电源片段；返回是否可以通过。"""

    def build_config(self, base: Any = None) -> dict[str, Any]:
        """把电源片段合并进 ``base`` 编辑文档并返回。"""

    def apply_config(self, config: dict[str, Any]) -> None:
        """把编辑文档里的电源字段回填到控件；失败时抛出 ``ConfigBackfillError``。"""


def close_instrument_port(port: Any) -> tuple[BaseException, ...]:
    """关闭仪器端口并返回**未能完成的清理错误**。

    空元组表示已确认释放。设备适配器的 ``close_all()`` 会返回逐项错误而不是保证
    抛出，因此只判断异常会把“RF 未确认关闭 / 电源仍在输出”当成成功，这里必须
    把返回值一并收敛成错误元组；调用方据此决定是否保留端口引用以便重试。
    """
    if port is None:
        return ()
    close_all = getattr(port, "close_all", None)
    if close_all is not None:
        try:
            return _cleanup_errors(close_all(close_rf=True))
        except Exception as failure:  # noqa: BLE001 - 清理异常必须进入记录，不能让界面崩溃
            return (failure,)
    safe_shutdown = getattr(port, "safe_shutdown", None)
    if safe_shutdown is not None:
        try:
            return _cleanup_errors(safe_shutdown())
        except Exception as failure:  # noqa: BLE001 - 同上
            return (failure,)
    # 没有关闭入口：没有已知资源需要释放，但也如实返回“无需释放”。
    return ()


def settle_instrument_stage(port: Any) -> tuple[BaseException, ...] | None:
    """把成功结束的阶段端口带回可复用状态。

    返回空元组表示已确认可以复用；非空元组表示阶段结算失败；``None`` 表示端口
    没有阶段结算入口——无法确认输出已经关闭，调用方必须按完整关闭处理，绝不能把
    “没有报错”当成可以复用。
    """
    if port is None:
        return ()
    end_stage = getattr(port, "end_stage", None)
    if not callable(end_stage):
        return None
    try:
        end_stage()
    except Exception as failure:  # noqa: BLE001 - 结算失败必须进入关闭流程，不能从 Qt 槽抛出
        return (failure,)
    return ()


def _cleanup_errors(result: Any) -> tuple[BaseException, ...]:
    """把 ``close_all()`` 的返回值收敛成错误元组（``None`` 视为无错误）。"""
    if result is None:
        return ()
    if isinstance(result, BaseException):
        return (result,)
    try:
        items = tuple(result)
    except TypeError:
        return (RuntimeError(f"端口关闭返回了无法判定的结果: {result!r}"),)
    errors: list[BaseException] = []
    for item in items:
        if item is None:
            continue
        errors.append(item if isinstance(item, BaseException) else RuntimeError(str(item)))
    return tuple(errors)


def describe_cleanup_errors(errors: Iterable[BaseException]) -> str:
    """把清理错误列表写成一行可读文本，供日志与界面提示使用。"""
    parts = []
    for error in errors:
        detail = str(error)
        parts.append(
            f"{type(error).__name__}: {detail}" if detail else type(error).__name__
        )
    return "；".join(parts)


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
    """呈现层运行协调器：单一持有配置、运行契约和仪器端口。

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
        # 命名配置快照是独立持久化能力；组合根注入，协调器不直接依赖文件系统实现。
        self.configuration_snapshots = configuration_snapshots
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
        self._instrument_worker_factory = instrument_worker_factory
        self._instrument_recovery_worker_factory = instrument_recovery_worker_factory
        # 首次启动的模板读取器由组合根注入：协调器不 import 基础设施，也不自己
        # 打开 JSON 文件；缺少模板读取器时保留原有的“无模板可用”行为。
        self._configuration_template = configuration_template
        # Mock 场景与正式结果的只读路径服务只由组合根注入；协调器只按测量类型
        # 取路径，不 import 基础设施，也不把“是否装配数据服务”当作路径开关。
        self._mock_paths = mock_paths
        # 本次加载是否从模板生成了当前配置；窗口在界面装配完成后据此提示用户。
        self.seeded_configuration_from_template = False
        self.test_config_page: TestConfigurationPagePort | None = None
        self.power_page: PowerConfigurationPagePort | None = None
        self.configuration_editor: ConfigurationEditor | None = None
        self.config: dict[str, Any] = {}
        self.prepared_run: Any = None
        # 上一次连接成功后保留、可被下一次相同配置连接复用的执行上下文。它已有
        # 配置/硬件快照，但当前不一定持有端口；保存配置本身不会创建它。
        self.background_run: Any = None
        self.instrument_ctrl: Any = None
        self.instrument_worker: Any = None
        # 业务五类信号由窗口 binding 管理；这里只监听真正的 QThread.finished。
        self._connection_thread_lifecycle: WorkerLifecycleCoordinator | None = None
        self._connection_cleanup: Callable[[], None] | None = None
        self._connection_cleanup_pending = False
        self._connection_shutdown_waiting = False
        self._recovery_worker: Any | None = None
        self._recovery_error = ""
        self._recovery_succeeded = False
        self.last_save_error: Exception | None = None
        self.last_load_error: Exception | None = None
        self.last_configuration_snapshot: ConfigurationSnapshot | None = None
        # ``_mock_snapshot_name`` 是加载快照时的 Mock 身份入口；名称只是入口，
        # 仿真态由「Mock 身份 + 已提交的仿真上下文」两个事实共同表达，不做字符串
        # 相等判断。
        self._mock_snapshot_name: str | None = None
        # 最终化事务：待提交运行在连接成功前不写进 prepared_run，也不交给测量页。
        self._pending_run: Any = None
        # 待提交运行是否由本次连接事务新建。复用了上一次连接留下的语义一致上下文时
        # 为 ``False``：连接失败只能清掉待提交引用，不能撤销那份仍在使用的运行目录。
        self._pending_run_created_here = False
        # 最近一次保存/加载的配置与当前执行会话语义是否不同。为 ``True`` 时最终入口
        # 必须按当前配置重新冻结上下文，不能静默重连旧会话。
        self._saved_configuration_pending = False
        self._reconnecting = False
        self.connection_cancelling = False
        self._state = RunFlowState.DEVICE_SELECTION
        # 清理失败的端口进入未决清单：绝不因为一次失败就丢掉引用，现场可重试。
        self._unreleased_ports: list[Any] = []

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

    # ---- 配置页适配 ----

    def bind_test_config_page(self, page: Any) -> None:
        """登记配置页；页面只需实现 :class:`TestConfigurationPagePort` 的五个能力。"""
        missing = [
            name for name in _TEST_CONFIG_PAGE_MEMBERS if not callable(getattr(page, name, None))
        ]
        if missing:
            raise TypeError("配置页缺少协调器所需能力: " + ", ".join(missing))
        self.test_config_page = page
        self.run_status_changed(self.run_status_text())

    def bind_power_page(self, page: Any) -> None:
        """登记独立电源页；片段由协调器合并进唯一的编辑草稿。"""
        missing = [
            name for name in _POWER_PAGE_MEMBERS if not callable(getattr(page, name, None))
        ]
        if missing:
            raise TypeError("电源配置页缺少协调器所需能力: " + ", ".join(missing))
        self.power_page = page

    def _require_test_config_page(self) -> TestConfigurationPagePort:
        page = self.test_config_page
        if page is None:
            raise RuntimeError("未登记配置页，无法读写界面配置")
        return page

    # ---- 配置状态 ----

    def load_configuration(self) -> dict[str, Any]:
        """通过 GUI 数据服务读取正式配置；当前配置缺失时用入库模板生成。

        首次启动/新克隆没有 ``config.json`` 时，用组合根注入的模板读取器取一份完整
        默认配置，并经配置端口的唯一保存入口写成当前配置。模板不是“每层默认值”：
        一旦生成，后续只读写当前配置，模板保持只读。

        其它读取失败（损坏、无权限）仍按原行为告警并保持空配置，不拿模板掩盖真实
        错误。
        """
        try:
            self.config = dict(self.gui_data_service.configuration.load())
        except FileNotFoundError:
            self.config = self._seed_configuration_from_template()
        except Exception as failure:  # noqa: BLE001 - 读取失败必须让用户看到，而不是带着旧配置运行
            self._warn("配置加载", f"无法加载配置文件: {failure}")
            self.config = {}
            self.seeded_configuration_from_template = False
        else:
            self.seeded_configuration_from_template = False
        self._sync_page_read_only()
        return self.config

    def _seed_configuration_from_template(self) -> dict[str, Any]:
        """当前配置不存在时，从入库模板生成一份本机当前配置。

        生成仍走 ``gui_data_service.configuration.save``（配置仓储的唯一写入口）；
        模板只读，后续保存只改写当前配置。失败不在启动阶段抛异常：界面按“没有配置”
        启动，并把原始原因提示给用户。
        """
        self.seeded_configuration_from_template = False
        loader = self._configuration_template
        if loader is None:
            self._warn("配置加载", "当前配置不存在，且未装配默认配置模板")
            return {}
        try:
            template = dict(loader())
            if not template:
                raise ValueError("默认配置模板为空")
            self.gui_data_service.configuration.save(template)
        except (OSError, ValueError, TypeError) as failure:
            self._warn("配置加载", f"当前配置不存在，且未能从默认模板生成: {failure}")
            return {}
        self.seeded_configuration_from_template = True
        return template

    def editing_read_only_reason(self) -> str | None:
        """当前编辑文档为何只读；可编辑时返回 ``None``。

        版本门禁归 application 的 authoring 服务（1.0 只读）；窗口与两个
        配置页只消费这个结论，不各自识别 ``schema_version`` 或复制迁移规则。
        """
        service = ConfigurationAuthoringService()
        return service.save_block_reason(
            ConfigurationEditingDocument.from_mapping(self.config)
        )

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
        """把只读结论同步到两页；返回版本门禁原因（可编辑时为 ``None``）。

        版本只读与 Mock 只读是两种事实：版本只读由 authoring 版本门禁给出，会同时
        禁用最终入口；Mock 只读只锁定参数与保存，保留“连接仪器”作为进入仿真运行
        的确认动作。电源页没有最终入口，两种原因合并显示。
        """
        reason = self.editing_read_only_reason()
        mock_reason = self.simulation_read_only_reason()
        if self.configuration_editor is not None:
            self.configuration_editor.set_read_only(reason, simulation_reason=mock_reason)
            return reason
        page = self.test_config_page
        if page is not None:
            setter = getattr(page, "set_read_only", None)
            if callable(setter):
                setter(reason)
            simulation_setter = getattr(page, "set_simulation_mode", None)
            if callable(simulation_setter):
                simulation_setter(mock_reason is not None, mock_reason)
        power = self.power_page
        if power is not None:
            setter = getattr(power, "set_read_only", None)
            if callable(setter):
                setter(reason or mock_reason)
        return reason

    def build_configuration_from_ui(self) -> dict[str, Any]:
        """合并两页的片段：测试配置页先写，电源页只覆盖自己负责的字段。

        顺序固定为“测试配置页 → 电源页”：测试配置页拥有测试参数与设备连接，
        电源页只把 ``instruments.power_supplies``、``power_supply_assignment`` 与
        ``dut_config.drain_channel`` 合并进来，因此两页尚未保存的编辑都不会被对方
        整段覆盖。
        """
        if self.configuration_editor is not None:
            return self.configuration_editor.build_config(self.config)
        page = self._require_test_config_page()
        config = page.build_config(self.config)
        power = self.power_page
        if power is not None:
            config = power.build_config(config)
        return config

    def validate_configuration(self) -> bool:
        """统一校验两页；最终动作只在这里放行。

        先把两页当前读数合成唯一草稿（并回推两页），再让各页校验自己负责的字段：
        测试配置页看测试参数、绑定与非电源部分的正式校验，电源页只看电源字段的问题。
        两页结果合起来仍是完整正式校验，因此最终动作不会放行一份有问题的配置；同时
        各自的问题只出现在自己的页面上，不会互相误报。
        """
        page = self.test_config_page
        if page is None:
            return False
        self.update_configuration_from_ui()
        if not page.validate():
            return False
        power = self.power_page
        if power is not None and not power.validate():
            return False
        return True

    def update_configuration_from_ui(self) -> dict[str, Any]:
        """用当前控件值替换协调器持有的配置副本。

        只读文档（例如 1.0）不接受页面读数：控件已被禁用，任何合并都只会把待迁移的
        旧文档就地改写。此时保持文档原样，保存与最终动作由版本门禁拒绝。
        """
        if self.editing_read_only_reason() is not None or self.is_mock_mode():
            # Mock 配置与版本只读一样不接受页面读数：控件已锁定，合并只会把加载的
            # 配置文档改写成控件默认值。
            return self.config
        self.config = self.build_configuration_from_ui()
        self._push_config_to_page()
        return self.config

    def _push_config_to_page(self) -> None:
        """让两页持有与协调器相同的配置副本。

        ``config`` 不在两个页面协议的能力清单里（它会让 ``runtime_checkable`` 协议
        退化为数据协议），但页面组装与保存都以它作为基线，因此协调器写完配置后仍要
        同步这一份副本。两页共享同一份编辑草稿，页面之间不互相持有实例。
        """
        for page in (self.test_config_page, self.power_page):
            if page is not None:
                page.config = self.config

    def save_configuration(self) -> bool:
        """把当前配置写为正式配置；失败时保留 :attr:`last_save_error`。

        这是一次完整的“编写 + 保存”：先在应用边界用
        :class:`application.configuration_authoring.ConfigurationAuthoringService`
        生成正式文档（校验失败就不会写盘），再经 ``ConfigurationPort.save`` 交给配置
        仓储的原子写入。界面不接触文件、序列化格式或临时文件，运行快照也不走这里。

        版本门禁在 ``author_document`` 内先于任何字段改写执行，因此只读文档（1.0）
        即使绕过被禁用的界面按钮调用这里，也不会被迁移或写盘；配合
        :meth:`update_configuration_from_ui` 的只读保护，保存路径不会先把旧文档
        就地改写。

        这是纯配置保存：写盘成功后不会创建或切换后台执行上下文，也不会连接仪器。
        执行上下文只在用户点击“连接仪器”并进入最终化事务时冻结。这样配置快照可以
        在没有硬件、没有端口的情况下独立复用。Mock 仿真配置只读，连这一入口也拒绝，
        避免绕过被禁用的保存按钮改写 ``config.json``。
        """
        if self.is_mock_mode():
            failure = ConfigurationError(MOCK_SIMULATION_READ_ONLY_REASON)
            self.last_save_error = failure
            return False
        try:
            self.config = ConfigurationAuthoringService().author_document(
                ConfigurationEditingDocument.from_mapping(self.config)
            )
            self._push_config_to_page()
            self.gui_data_service.configuration.save(self.config)
        except Exception as failure:  # noqa: BLE001 - 界面需要原始原因，写入失败不得静默
            self.last_save_error = failure
            return False
        self.last_save_error = None
        self._sync_page_read_only()
        # 保存不创建后台上下文；已有连接会话只在配置语义变化时禁止快捷重连，最终化
        # 会按当前配置创建新的执行上下文。
        self._saved_configuration_pending = (
            self.prepared_run is not None
            and not _configurations_equivalent(
                getattr(self.prepared_run, "hardware_config", None), self.config
            )
        )
        return True

    def save_named_configuration(
        self,
        display_name: str,
        *,
        rack_slots: Mapping[str, int] | None = None,
    ) -> ConfigurationSaveOutcome:
        """保存用户命名的可复用配置快照，不创建执行上下文。

        ``rack_slots`` 是仪器排布页当前的九宫格格位，只随快照元数据保存，供下次
        加载时恢复界面；它不写进正式配置文档，也不参与运行校验。

        命名快照是**可继续编辑的配置草稿**，不是一次可运行会话：保存前必须把两页
        当前读数合并进同一份文档（电源页的未保存修改也要落盘），但不要求电源上电
        计划已经达到可运行状态；完整运行校验仍由“连接仪器”执行。测试配置页的字段
        校验在保存按钮处已经执行，这里再守一次，避免绕过页面直接调用时写入非法文档。

        当前工作配置与命名快照是两次持久化，前者成功、后者失败时返回部分成功结果，
        让界面明确告诉用户“当前配置已保存，快照未保存”，而不是把两份文件混成一句
        “保存失败”。
        """
        self.last_configuration_snapshot = None
        if self.is_mock_mode():
            failure = RuntimeError(MOCK_SIMULATION_READ_ONLY_REASON)
            self.last_save_error = failure
            return ConfigurationSaveOutcome(False, None, failure)
        try:
            validate_configuration_name(display_name)
        except (TypeError, ValueError) as failure:
            self.last_save_error = failure
            return ConfigurationSaveOutcome(False, None, failure)
        if self.configuration_snapshots is None:
            failure = RuntimeError("配置快照仓储未装配")
            self.last_save_error = failure
            return ConfigurationSaveOutcome(False, None, failure)
        if self.configuration_editor is not None:
            errors = self.configuration_editor.input_errors()
            if errors:
                failure = ValueError("；".join(errors.values()))
                self.last_save_error = failure
                return ConfigurationSaveOutcome(False, None, failure)
        # 先同步两页读数，再只做配置页字段校验；电源页的“是否可运行”留给连接事务。
        self.update_configuration_from_ui()
        page = self.test_config_page
        if page is None or not page.validate():
            failure = ValueError("配置校验未通过，未保存当前配置或命名快照")
            self.last_save_error = failure
            return ConfigurationSaveOutcome(False, None, failure)
        if not self.save_configuration():
            return ConfigurationSaveOutcome(False, None, self.last_save_error)
        try:
            if rack_slots:
                snapshot = self.configuration_snapshots.save(
                    display_name, self.config, rack_slots=rack_slots
                )
            else:
                snapshot = self.configuration_snapshots.save(display_name, self.config)
        except (OSError, ValueError) as failure:
            # 根配置已经在上一行写成功：这份结果必须保留“部分成功”的事实。
            self.last_configuration_snapshot = None
            self.last_save_error = RuntimeError(
                f"当前工作配置已保存，但命名配置快照未保存: {failure}"
            )
            return ConfigurationSaveOutcome(True, None, self.last_save_error)
        self.last_configuration_snapshot = snapshot
        self.last_save_error = None
        return ConfigurationSaveOutcome(True, snapshot, None)

    def load_named_configuration(
        self, path: str | Path, *, display_name: str | None = None,
        prepare_projection: Callable[[dict[str, Any]], None] | None = None,
    ) -> bool:
        """加载用户明确选择的配置快照，只更新编辑草稿，不创建执行上下文。

        ``display_name`` 是快照库里的显示名称：Mock 识别只在这里发生一次，名称只是
        候选入口，真正的配置匹配与场景检查在“连接仪器”时完成。省略名称时按普通
        配置处理，避免把调用方没声明的配置误当成仿真配置。Mock 配置与执行会话
        严格互斥：只有当前没有运行、端口或待提交运行时才允许加载。

        ``prepare_projection`` 在回填和提交前计算额外的界面投影，不得修改草稿或界面。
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
        if self.configuration_snapshots is None:
            self.last_load_error = RuntimeError("配置快照仓储未装配")
            self._warn("加载配置失败", "配置快照仓储未装配")
            return False
        try:
            document = self.configuration_snapshots.load(path)
            if not isinstance(document, dict):
                raise ValueError("配置快照根节点必须是对象")
            page = self.test_config_page
            if page is None:
                raise RuntimeError("未登记配置页，无法回填配置")
            draft = copy.deepcopy(document)
            if prepare_projection is not None:
                prepare_projection(draft)
            self._apply_configuration_to_pages(draft)
        except (OSError, ValueError, RuntimeError) as failure:
            self.last_load_error = failure
            self._log(f"加载配置失败: {failure}")
            self._warn("加载配置失败", str(failure))
            return False

        self.config = draft
        self.last_configuration_snapshot = None
        self.last_save_error = None
        # 每次成功加载都重设模拟身份：普通快照会清掉上一份 Mock 的候选与只读状态，
        # 仿真运行也绝不跨配置保留。
        self._mock_snapshot_name = mock_name
        if mock_name is not None:
            self._set_state(RunFlowState.CONFIGURING)
        self._sync_page_read_only()
        self._saved_configuration_pending = (
            self.prepared_run is not None
            and not _configurations_equivalent(
                getattr(self.prepared_run, "hardware_config", None), self.config
            )
        )
        self.run_status_changed(self.run_status_text())
        self._log(f"已加载配置快照: {Path(path).name}")
        if self._mock_snapshot_name is not None:
            self._log(
                "已加载 Mock 仿真配置；点击“连接仪器”进入仿真运行，"
                "只在仿真数据根创建运行，不会打开 VISA 或改写正式结果目录"
            )
        return True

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
        """显式放弃当前窗口中的运行会话；返回是否已安全放弃。

        这是“返回欢迎页”唯一的会话清理入口：先拒绝测量进行中、连接线程未结束、
        最终化事务未完成或存在未决端口清理的状态，再释放当前仪器端口。只有确认
        端口已经安全释放后才清除内存中的当前运行/后台运行绑定，并把流程状态回到
        设备选择初态。

        “放弃”只解除**本窗口的内存绑定**：不调用待提交运行撤销、不删除已保存的
        运行目录、配置文件和历史记录；以后仍可从历史入口重新加载。

        清理失败时保留未决端口引用与当前运行身份，返回 ``False``，绝不假装已经
        进入一个干净的新会话——调用方必须留在原流程并报告失败。
        """
        blocker = self._session_abandon_blocker()
        if blocker is not None:
            self._refuse_session_abandon(blocker)
            return False
        if not self.release_instrument_port() or self.has_unreleased_ports():
            self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self._log(
                "返回欢迎页未生效：当前仪器端口未能确认安全释放；"
                "当前运行保持不变，端口已进入未决清理清单"
            )
            self._warn(
                "无法返回欢迎页",
                "当前仪器端口未能完成安全清理；请在现场确认仪器已断开并重试清理后再返回",
            )
            return False
        self._forget_session_run_identity()
        self._sync_page_read_only()
        self._set_state(RunFlowState.DEVICE_SELECTION)
        # 状态可能本来就是 DEVICE_SELECTION：_set_state 会提前返回，运行状态文案
        # 必须在这里显式刷新，否则界面仍显示已清除的运行。
        self.run_status_changed(self.run_status_text())
        self._log("已放弃当前运行会话；运行目录与历史数据保持不变")
        return True

    def _session_abandon_blocker(self) -> str | None:
        """返回不允许放弃会话的原因；可以放弃时返回 ``None``。

        只读测量/连接状态、最终化事务与未决清理清单，不改动运行身份：调用方被
        拒绝后必须还能留在原流程继续操作。
        """
        if self._measurement_is_active():
            return "测量正在运行；请先结束或停止测量，再返回欢迎页"
        if self.instrument_worker_running():
            return "仪器连接仍在进行；请等待连接结束后再返回欢迎页"
        if self._state is RunFlowState.FINALIZING or self._pending_run is not None:
            return "最终动作正在进行；请先完成或取消当前最终动作，再返回欢迎页"
        if self.has_unreleased_ports() or self._state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            return "存在未完成的仪器清理；请在现场确认仪器已断开并完成清理后再返回欢迎页"
        return None

    def _refuse_session_abandon(self, reason: str) -> None:
        """报告拒绝原因；未决清理状态继续保持阻断。

        最终化事务有自己的状态机（由补偿路径收尾），这里不能把它改写成人工清理，
        否则连接结果回来时事务会被当成已取消。
        """
        self._log(f"未返回欢迎页：{reason}")
        self._warn("无法返回欢迎页", reason)
        if (
            self._state is not RunFlowState.FINALIZING
            and self.has_unreleased_ports()
        ):
            self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)

    def _forget_session_run_identity(self) -> None:
        """只清除内存中的会话运行绑定，不触碰磁盘上的运行目录。

        调用前必须已确认端口清理成功且没有未提交运行：这里不撤销、不删除任何
        运行，因此清除引用不会让“已保存但尚未提交”的运行失去所有者。模拟身份
        与正式运行一起清除，保证返回欢迎页后不会把 Mock 只读状态带进下一份配置。
        """
        self.prepared_run = None
        self.background_run = None
        self._pending_run_created_here = False
        self._reconnecting = False
        self._saved_configuration_pending = False
        self._simulated_run = None
        self._mock_snapshot_name = None

    # ---- 最终化事务 ----

    def finalize_configuration(
        self, bind_signals: Callable[[Any], Callable[[], None]] | None = None
    ) -> bool:
        """最终化事务入口：保存 → 释放旧端口 → 冻结待提交运行 → 启动连接检查。

        返回是否已经启动事务。连接结果是异步的：成功后由
        :meth:`commit_finalization` 原子提交 ``_pending_run`` 与新端口；失败由
        :meth:`fail_finalization` / :meth:`cancel_finalization` 补偿。任何同步失败
        都不会切换 ``prepared_run``，也不会留下“已提交运行 + 未连接端口”。

        已有运行但端口丢失（``RECONNECT_REQUIRED``）时，同一入口只重连已有运行：
        不保存配置、不创建新运行。
        """
        if self._refuse_while_measuring("无法完成配置"):
            return False
        if self._state is RunFlowState.FINALIZING:
            self._log("最终动作正在进行，忽略重复提交")
            return False
        if self._connection_cleanup_pending:
            self._warn(
                "无法完成配置",
                "上一次连接 worker 尚未完成清理；请重试关闭窗口后再连接",
            )
            return False
        if self.has_unreleased_ports() or self._state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self._warn(
                "无法完成配置",
                "存在未完成的仪器清理；请在现场确认仪器已断开并重试清理后再提交",
            )
            return False
        if self._simulated_run is not None:
            return self._finalize_simulated_run()
        if self._mock_snapshot_name is not None:
            return self._enter_simulated_run()
        if self._should_reconnect():
            return self._start_reconnect(bind_signals)
        pending = self.prepare_pending_run()
        if pending is None:
            return False
        if not self._start_connection_worker(pending, bind_signals):
            if self._state is RunFlowState.FINALIZING:
                self._abort_finalization("连接检查未能启动")
            return False
        return True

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
            self.prepared_run = assembly.prepared_run
            self.background_run = assembly.prepared_run
            self._pending_run = None
            self._pending_run_created_here = False
            self._saved_configuration_pending = False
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
            "prepared_run": self.prepared_run,
            "background_run": self.background_run,
            "pending_run": self._pending_run,
            "pending_run_created_here": self._pending_run_created_here,
            "saved_configuration_pending": self._saved_configuration_pending,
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
        self.prepared_run = snapshot["prepared_run"]
        self.background_run = snapshot["background_run"]
        self._pending_run = snapshot["pending_run"]
        self._pending_run_created_here = snapshot["pending_run_created_here"]
        self._saved_configuration_pending = snapshot["saved_configuration_pending"]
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
        self._reconnecting = False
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

    def prepare_pending_run(self):
        """事务步骤：校验、保存、释放旧端口并冻结待提交运行（不提交）。

        成功时 ``_pending_run`` 就绪、状态为 ``FINALIZING``，但 ``prepared_run``
        保持不变；连接检查成功前，测量页无法消费这份运行。
        """
        if self._refuse_while_measuring("无法完成配置"):
            return None
        if self._pending_run is not None:
            self._log("已存在未提交的待提交运行；请先完成或取消当前最终动作")
            return None
        if self.has_unreleased_ports() or self._state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self._warn(
                "无法完成配置",
                "存在未完成的仪器清理；请在现场确认仪器已断开并重试清理后再提交",
            )
            return None
        page = self.test_config_page
        if page is None or not self.validate_configuration():
            self._log("配置校验失败：未保存配置，也未创建执行会话")
            return None
        if not self._save_configuration_for_finalize():
            return None
        if not self._release_previous_port_for_finalize():
            return None
        pending, created = self._freeze_pending_run()
        if pending is None:
            return None
        self._stage_pending_run(pending, created_here=created)
        self._set_state(RunFlowState.FINALIZING)
        self._log(
            f"已冻结待提交运行 {pending.run_id}，运行目录: {pending.run_directory}"
        )
        return pending

    def _save_configuration_for_finalize(self) -> bool:
        """步骤：从页面读取完整配置并写入正式配置。失败不释放旧端口。"""
        self.update_configuration_from_ui()
        if not self.save_configuration():
            self._log(f"配置保存失败: {self.last_save_error}")
            self._warn("最终化失败", f"配置保存失败: {self.last_save_error}")
            return False
        if self.configuration_editor is not None:
            self.configuration_editor.mark_clean()
            return True
        for page in (self.test_config_page, self.power_page):
            mark_clean = getattr(page, "mark_clean", None)
            if callable(mark_clean):
                mark_clean()
        return True

    def _release_previous_port_for_finalize(self) -> bool:
        """步骤：释放上一次连接的端口；失败进入未决清理并阻断本次事务。"""
        if self.release_instrument_for_new_run():
            return True
        self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self._log(
            "上一次连接的仪器未能安全释放；当前运行保持不变，"
            "端口已进入未决清理清单"
        )
        self._warn(
            "最终化未生效",
            "上一次连接的仪器未能完成安全清理；请在现场确认仪器已断开后重试",
        )
        return False

    def _stage_pending_run(self, run: Any, *, created_here: bool) -> None:
        """登记待提交运行，并记录它是否由本次连接事务新建。

        ``created_here=False`` 表示复用了上一次连接留下的语义一致上下文：连接失败时
        只能清掉待提交引用，不能撤销那份仍在使用的运行目录。所有权是补偿判据的一部分，
        因此引用与标志必须同时写入，任何调用方都不能只设置其中一个。
        """
        self._pending_run = run
        self._pending_run_created_here = created_here

    def _freeze_pending_run(self):
        """步骤：把当前配置冻结为执行上下文；失败不切换当前运行。

        返回 ``(上下文, 是否本次新建)``；失败返回 ``(None, False)``。

        执行上下文只在“连接仪器”事务里创建。若已有语义一致且契约仍可用的后台上下文
        （例如上一次连接成功后保留的上下文），直接复用它，绝不为同一份配置再写第二个
        运行目录；``False`` 让补偿路径知道这份上下文不需要随连接失败删除。
        """
        reusable = self._reusable_run_context()
        if reusable is not None:
            self.background_run = reusable
            self._log(
                f"复用后台运行上下文 {getattr(reusable, 'run_id', reusable)}，"
                "不重复冻结执行上下文"
            )
            return reusable, False
        try:
            pending: PreparedRun = self._factories.run_preparation.prepare(
                str(self.config_path),
                # 运行上下文必须是冻结快照：保存后界面继续编辑时不共享同一份嵌套字典。
                hardware_config=copy.deepcopy(self.config),
            )
        except Exception as failure:  # noqa: BLE001 - 建运行失败必须回到界面，且不得切换运行
            self._log(f"冻结待提交运行失败: {failure}")
            # 最终化是用户明确要求的一次动作：失败必须弹到界面上。
            self._warn("最终化失败", str(failure))
            # 旧端口已在冻结前释放；旧运行若还在，只能通过重新连接继续。
            if self.prepared_run is not None:
                self._set_state(RunFlowState.RECONNECT_REQUIRED)
            return None, False
        self.background_run = pending
        return pending, True

    def can_reconnect_current_run(self) -> bool:
        """最终入口是否只会重连当前执行会话。

        页面用它决定按钮文案：端口丢失后若用户又保存/加载了语义不同的配置，按钮
        必须回到“连接仪器”，否则用户会以为在重连旧会话，实际却丢掉刚保存的配置。
        """
        return self._should_reconnect()

    def _should_reconnect(self) -> bool:
        return (
            self._state is RunFlowState.RECONNECT_REQUIRED
            and self.prepared_run is not None
            and self.instrument_ctrl is None
            # 最近一次保存或加载的配置与当前执行会话语义不同：本次入口必须按当前
            # 配置重新冻结执行上下文，不能静默重连旧会话。
            and not self._saved_configuration_pending
        )

    def _start_reconnect(self, bind_signals: Callable[[Any], Callable[[], None]] | None) -> bool:
        """重连已有运行：不保存配置、不创建新运行，只提交新端口。"""
        if self._simulated_run is not None:
            # 仿真运行没有真实仪器可连接：重连只重建端口。
            return self._finalize_simulated_run()
        run = self.prepared_run
        if run is None:
            self._warn("重新连接失败", "没有可重新连接的运行")
            return False
        self._reconnecting = True
        self._set_state(RunFlowState.FINALIZING)
        self._log(f"重新连接运行 {getattr(run, 'run_id', run)} 的仪器")
        if not self._start_connection_worker(run, bind_signals):
            self._reconnecting = False
            if self._state is RunFlowState.FINALIZING:
                self._set_state(RunFlowState.RECONNECT_REQUIRED)
            return False
        return True

    def commit_finalization(self, controller: Any) -> bool:
        """连接成功：把新端口与 ``_pending_run`` 一次性提交为当前运行。

        新端口注入失败时关闭刚拿到的端口，并走失败补偿；调用方据此不要导航到
        测量区。
        """
        if self._state is RunFlowState.FINALIZING and self.connection_cancelling:
            self._close_and_record(controller)
            self._abort_finalization("用户取消连接")
            return False
        if self._state is not RunFlowState.FINALIZING:
            self._log("没有进行中的最终动作；忽略迟到的端口提交")
            errors = close_instrument_port(controller)
            if errors:
                self._log("迟到端口清理失败: " + describe_cleanup_errors(errors))
                self._remember_unreleased_port(controller)
                self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            return False
        target = self.prepared_run if self._reconnecting else self._pending_run
        if target is None:
            self._close_and_record(controller)
            self._abort_finalization("待提交运行缺失，不能提交端口")
            return False
        if not self.accept_instrument_controller(controller):
            self._abort_finalization("新端口交接失败")
            return False
        if not self._reconnecting:
            # 原子提交：端口已经就绪，此时才把待提交运行交给测量页。
            self.prepared_run = target
            self._pending_run = None
            # 已提交的运行同时就是最新的后台上下文：下一次保存未变化时直接复用它。
            self.background_run = target
        elif self.background_run is None:
            # 重连不覆盖更新的后台上下文：端口丢失后用户可能已经保存了另一份配置，
            # 静默把它换回旧运行会让最近一次保存失去对应的运行目录。
            self.background_run = target
        self._pending_run_created_here = False
        self._saved_configuration_pending = False
        self._reconnecting = False
        self._set_state(RunFlowState.CONNECTED)
        self._log(
            f"已提交运行 {getattr(target, 'run_id', target)} 与仪器端口"
        )
        return True

    def fail_finalization(self, reason: str = "") -> bool:
        """连接检查失败：关闭新端口、补偿待提交运行并标记后续状态。"""
        return self._abort_finalization(reason or "仪器连接失败")

    def request_connection_cancel(self) -> bool:
        """Record cancellation before asking the worker to stop handing off a port."""
        worker = self.instrument_worker
        if self._state is not RunFlowState.FINALIZING or worker is None or self.connection_cancelling:
            return False
        self.connection_cancelling = True
        worker.stop()
        return True

    def cancel_finalization(self, reason: str = "") -> bool:
        """用户取消最终动作：与失败补偿共用同一套清理，但不弹错误提示。"""
        return self._abort_finalization(reason or "用户取消最终动作")

    def _abort_finalization(self, reason: str) -> bool:
        # worker 在停止/异常路径自行关闭端口；未确认关闭的引用必须先收管，
        # 否则协调器会误以为没有未决清理而允许下一次事务。
        adopted = self._adopt_worker_unreleased_port()
        if self._state is not RunFlowState.FINALIZING:
            if adopted:
                self._require_manual_cleanup(reason)
            self._log(f"忽略迟到的连接结束事件: {reason}")
            return False
        if self.instrument_ctrl is not None:
            self.release_instrument_port()
        self.connection_cancelling = False
        reconnecting, self._reconnecting = self._reconnecting, False
        if self.has_unreleased_ports():
            self._require_manual_cleanup(reason)
            return False
        compensated = True
        if not reconnecting and self._pending_run is not None:
            compensated = self._compensate_pending_run()
        if not compensated:
            self._require_manual_cleanup(reason)
            self._log(f"最终动作未完成且需要人工清理: {reason}")
            return False
        if self.prepared_run is not None:
            self._set_state(RunFlowState.RECONNECT_REQUIRED)
        else:
            self._set_state(RunFlowState.CONFIGURING)
        self._log(f"最终动作未提交: {reason}")
        return True

    def _require_manual_cleanup(self, reason: str) -> None:
        """进入人工清理状态：阻断后续事务并把原因交给用户。"""
        self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self._log(f"需要人工清理仪器端口: {reason}")
        self._warn(
            "仪器清理未完成",
            "未能确认仪器已安全断开；请在现场确认后重试清理，"
            "清理完成前不能开始测量或重新连接",
        )

    def _on_measurement_worker_error(self, reason: str) -> None:
        if self._adopt_worker_unreleased_port():
            self._require_manual_cleanup(reason)

    def _on_measurement_worker_thread_finished(self) -> None:
        if self._adopt_worker_unreleased_port():
            self._require_manual_cleanup("测量线程结束但仪器端口仍未确认关闭")

    def _adopt_worker_unreleased_port(self) -> bool:
        """收管 worker 自行关闭未确认的端口；返回是否收管了新端口。"""
        connection_adopted = self._adopt_worker_port(self.instrument_worker)
        recovery_adopted = self._adopt_worker_port(self._recovery_worker)
        measurement_worker = getattr(self.controller, "current_worker", None)
        measurement_adopted = self._adopt_worker_port(measurement_worker)
        return connection_adopted or recovery_adopted or measurement_adopted

    def has_pending_run(self) -> bool:
        """是否存在尚未提交的待提交运行。"""
        return self._pending_run is not None

    def abandon_pending_run(self) -> bool:
        """放弃尚未提交的待提交运行（与连接失败补偿共用同一套步骤）。

        只在最终动作之外重试补偿时使用，调用方必须先收尾连接 worker：线程还在
        运行时撤销运行目录会留下“目录已删、连接仍在进行”的半提交状态，因此这里
        直接拒绝。撤销失败保持 ``_pending_run`` 引用并进入人工清理，返回 ``False``；
        成功返回 ``True``。运行已开始或已结束时会由
        :func:`application.run_service.discard_unstarted_run` 拒绝，绝不删除已有的
        测量历史。
        """
        if self._pending_run is None:
            return True
        if self.has_unreleased_ports():
            return False
        if self.instrument_worker_running():
            self._log("仪器连接线程仍在运行；停止后才能撤销待提交运行")
            return False
        if not self._compensate_pending_run():
            self._require_manual_cleanup("待提交运行撤销失败")
            return False
        return True

    def _compensate_pending_run(self) -> bool:
        """守卫式放弃待提交运行；返回是否为干净补偿。

        补偿只撤销**本次连接事务新建**、且尚未开始运行的目录；这样一次失败的连接不会
        在磁盘上留下孤儿运行。复用了上一次连接留下的语义一致上下文时
        （``_pending_run_created_here`` 为 ``False``）只清掉待提交引用，保留运行目录。
        待提交运行就是当前已提交运行、或已开始产生结果时同样只清引用，避免误删正在
        使用的运行历史。
        """
        pending = self._pending_run
        if pending is None:
            return True
        if pending is self.prepared_run:
            self._pending_run = None
            self._pending_run_created_here = False
            self._log(
                f"运行 {getattr(pending, 'run_id', pending)} 已是当前运行，"
                "连接未完成时不撤销其目录"
            )
            return True
        if not self._pending_run_created_here:
            self._pending_run = None
            self._pending_run_created_here = False
            self._log(
                f"运行 {getattr(pending, 'run_id', pending)} 属于已完成的配置保存，"
                "连接未完成时保留其运行目录"
            )
            return True
        try:
            self._discard_pending_run(pending)
        except Exception as failure:  # noqa: BLE001 - 补偿失败必须阻断后续事务
            self._log(f"撤销待提交运行失败: {failure}")
            return False
        self._pending_run = None
        self._pending_run_created_here = False
        if self.background_run is pending:
            self.background_run = None
        self._log(
            f"待提交运行 {getattr(pending, 'run_id', pending)} 未提交，已放弃"
        )
        return True

    def _discard_pending_run(self, pending: Any) -> None:
        """撤销尚未开始的待提交运行目录。

        只删除“已创建且从未开始”的运行；业务判断在
        :func:`application.run_service.discard_unstarted_run`，仓储的
        ``discard_run()`` 仍只做底层删除。运行契约不完整时拒绝执行：无法证明它
        未开始就不能删除，补偿失败会把流程留在人工清理状态。
        """
        run_id = getattr(pending, "run_id", None)
        run_repository = getattr(pending, "run_repository", None)
        if not isinstance(run_id, str) or not run_id.strip() or run_repository is None:
            raise RunNotDiscardable(
                "待提交运行缺少运行契约（运行标识或运行仓储），无法安全撤销；"
                "请人工检查运行目录后重试"
            )
        discard_unstarted_run(run_repository, run_id)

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
        self._saved_configuration_pending = False
        # 打开的执行会话还没有端口：用户需要走“重新连接仪器”。
        self._set_state(RunFlowState.RECONNECT_REQUIRED)
        self._log(
            f"已重新打开执行会话 {prepared.run_id}，运行目录: {prepared.run_directory}"
        )
        return prepared

    def apply_run_configuration(self, prepared: Any) -> bool:
        """把已冻结运行配置同步到配置页；返回是否回填成功。"""
        page = self.test_config_page
        config = getattr(prepared, "hardware_config", None)
        if page is None:
            return False
        if not isinstance(config, dict):
            self._log("运行缺少可展示的硬件配置快照；配置页未回填")
            return False
        applier = getattr(page, "apply_config", None)
        if applier is None:
            self._log("配置页不支持回填冻结配置；配置页未回填")
            return False
        try:
            # 两页共享一份草稿：任一页回填失败时一起回滚，不留下半新半旧的界面。
            # 草稿与运行快照必须隔离：加载后的界面编辑不能就地改写 ``hardware_config``，
            # 否则“配置语义是否变化”会被污染，复用判断会把改动当成未变化。
            draft = copy.deepcopy(config)
            self._apply_configuration_to_pages(draft)
        except ConfigBackfillError as failure:
            self._log(f"冻结配置同步到配置页失败: {failure}")
            return False
        except Exception as failure:  # noqa: BLE001 - 展示失败不阻断运行契约，但必须可见
            self._log(f"冻结配置同步到配置页出现未预期错误: {failure}")
            return False
        self.config = draft
        # 历史运行快照也可能是 1.0：回填后同样进入只读，不允许把旧快照当编辑稿保存。
        self._sync_page_read_only()
        return True

    def _apply_configuration_to_pages(self, draft: dict[str, Any]) -> None:
        if self.configuration_editor is not None:
            self.configuration_editor.apply_config(draft)
        else:
            apply_config_to_pages([self.test_config_page, self.power_page], draft, log=self._log)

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
        if self.configuration_editor is not None:
            return self.configuration_editor.is_dirty()
        checker = getattr(self.test_config_page, "is_dirty", None)
        if not callable(checker):
            return False
        return checker() is True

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
        self._reconnecting = True
        self._set_state(RunFlowState.FINALIZING)
        if not self._start_connection_worker(run, bind_signals):
            self._reconnecting = False
            if self._state is RunFlowState.FINALIZING:
                self._set_state(RunFlowState.RECONNECT_REQUIRED)
            return False
        return True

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
        if self._connection_cleanup_pending:
            self._warn(
                "仪器连接失败",
                "上一次连接 worker 尚未完成清理；请重试关闭窗口后再连接",
            )
            return False
        if self.instrument_worker is not None:
            # 线程可能已结束但 GUI 尚未消费 QThread.finished；启动新连接前先按原
            # 顺序收尾，不能用新 worker 覆盖仍持有端口的旧引用。
            cleaned = self._run_cleanup_safely(
                lambda: self._cleanup_connection_worker(self.instrument_worker),
                "启动新连接前的旧 worker 清理异常",
            )
            if not cleaned:
                self._connection_cleanup_pending = True
                self._warn("仪器连接失败", "旧连接 worker 清理未完成，已保留资源供重试")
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
        worker = None
        try:
            worker = self._instrument_worker_factory(run)
            # 先保存身份，绑定失败时才能按同一入口清理；真线程结束与五类业务
            # 信号分开管理，不能拿业务 signals.finished 代替 QThread.finished。
            self.instrument_worker = worker
            self._connection_thread_lifecycle = WorkerLifecycleCoordinator(
                {}, self._on_connection_thread_finished
            )
            self._connection_thread_lifecycle.bind(worker)
            cleanup = bind_signals(worker) if bind_signals is not None else None
            if cleanup is not None and not callable(cleanup):
                raise TypeError("连接信号绑定入口必须返回 cleanup 可调用对象")
            self._connection_cleanup = cleanup
            worker.start()
        except Exception as failure:  # noqa: BLE001 - worker 无法启动必须回到界面并补偿事务
            if worker is not None:
                cleaned = self._run_cleanup_safely(
                    lambda: self._cleanup_connection_worker(worker),
                    "启动失败后的连接清理异常",
                )
                # 线程结束绑定已失效；失败时保留 worker 与业务 cleanup，由停止/
                # 关窗入口重试，不能用异常中断最终化事务补偿。
                if not cleaned:
                    self._connection_cleanup_pending = True
                    self._log("启动失败后连接资源未完成清理，保留 worker 供停止重试")
            self._log(f"无法启动仪器连接: {failure}")
            self._warn("仪器连接失败", f"无法启动仪器连接: {failure}")
            return False
        return True

    def accept_instrument_controller(self, controller: Any) -> bool:
        """验证并提交一个新端口；不负责释放旧端口或提交运行。

        旧端口必须先由最终化事务的释放步骤处理。这里只有在测量 controller 接受
        端口后才把引用交给协调器；注入失败时关闭刚拿到的端口，避免泄漏。
        """
        if controller is None:
            self._log("仪器连接没有返回端口")
            return False
        if self.instrument_ctrl is not None:
            self._log("端口交接前仍持有旧端口；拒绝覆盖，请先释放旧端口")
            # 新端口已由连接线程打开：不接管就必须关闭，不能让它泄漏。
            self._close_and_record(controller)
            return False
        try:
            self.controller.set_measurement_port(controller)
        except RuntimeError as failure:
            self._log(f"注入测量端口失败: {failure}")
            self._close_and_record(controller)
            return False
        self.instrument_ctrl = controller
        return True

    def release_instrument_port(self) -> bool:
        """释放当前端口；已连接运行随结果进入需重连或人工清理。"""
        if self._measurement_is_active():
            self._log("测量线程尚未收尾，保留仪器端口")
            return False
        port = self.instrument_ctrl
        if port is None:
            return True
        self.instrument_ctrl = None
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
        port = self.instrument_ctrl
        if port is None:
            return True
        self.instrument_ctrl = None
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
        port = self.instrument_ctrl
        if port is None:
            return True
        errors = settle_instrument_stage(port)
        if errors is None:
            self._log("仪器端口没有阶段结算入口；按完整关闭处理，下一阶段需要重新连接")
            return self._close_port_after_stage()
        if errors:
            self._log("阶段结束安全清理失败: " + describe_cleanup_errors(errors))
            return self._close_port_after_stage()
        self._log("阶段完成，仪器端口已确认安全并保留供下一阶段复用")
        return True

    def _close_port_after_stage(self) -> bool:
        """异常阶段：关闭端口；运行保留时进入需重连，清理失败进入人工处理。"""
        released = self.release_instrument_port()
        if not released:
            self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
        elif self.prepared_run is not None:
            self._set_state(RunFlowState.RECONNECT_REQUIRED)
        return released

    def _close_and_record(self, port: Any) -> bool:
        """关闭一个端口；失败时记录逐项错误并把它放进未决清理清单。"""
        errors = close_instrument_port(port)
        if not errors:
            self._forget_unreleased_port(port)
            return True
        self._log(f"仪器清理失败: {describe_cleanup_errors(errors)}")
        self._remember_unreleased_port(port)
        return False

    def _remember_unreleased_port(self, port: Any) -> None:
        if not any(existing is port for existing in self._unreleased_ports):
            self._unreleased_ports.append(port)

    def _forget_unreleased_port(self, port: Any) -> None:
        self._unreleased_ports = [
            existing for existing in self._unreleased_ports if existing is not port
        ]

    def has_unreleased_ports(self) -> bool:
        """是否存在清理未完成的端口（现场必须人工确认）。"""
        return bool(self._unreleased_ports)

    def unreleased_port_count(self) -> int:
        return len(self._unreleased_ports)

    @property
    def instrument_recovery_worker(self) -> Any | None:
        """当前恢复 worker；窗口只用于同步结束后的控件状态。"""
        return self._recovery_worker

    def instrument_recovery_in_progress(self) -> bool:
        """是否正在执行用户触发的“恢复连接并清理”。"""
        return self._recovery_worker is not None

    def start_instrument_recovery(self) -> bool:
        """按当前运行的冻结快照重建会话，并在新会话上完成安全清理。

        这是与“重试清理”显式分开的恢复入口：旧 VISA 会话失效后，继续向旧端口发送
        关闭命令没有意义。新会话确认安全之前不清除旧未决引用，也不提交端口或恢复
        测量；成功后才解除阻断并保留当前运行。
        """
        if self._state is not RunFlowState.MANUAL_CLEANUP_REQUIRED or not self._unreleased_ports:
            self._log("当前没有需要恢复连接的未决仪器清理")
            return False
        if self._refuse_while_measuring("恢复仪器连接失败"):
            return False
        if self.instrument_worker is not None or self.instrument_worker_running():
            self._warn("恢复仪器连接失败", "仪器线程仍在运行或尚未收尾；请等待当前操作结束后重试")
            return False
        run = self.prepared_run or self._pending_run
        if run is None:
            self._warn("恢复仪器连接失败", "当前没有可恢复的执行会话，无法确定仪器身份")
            return False
        worker = None
        try:
            worker = self._instrument_recovery_worker_factory(run)
            if worker is None:
                raise RuntimeError("恢复 worker 未创建")
            self._recovery_worker = worker
            self._recovery_error = ""
            self._recovery_succeeded = False
            worker.signals.result.connect(self._on_instrument_recovery_result)
            worker.signals.error.connect(self._on_instrument_recovery_error)
            worker.signals.stopped.connect(self._on_instrument_recovery_stopped)
            worker.signals.finished.connect(self._on_instrument_recovery_finished)
            worker.signals.message.connect(self._log)
            worker.start()
        except Exception as error:
            self._recovery_worker = None
            self._recovery_error = str(error) or type(error).__name__
            self._warn("恢复仪器连接失败", self._recovery_error)
            return False
        self._log("开始恢复仪器连接；仅重建会话并清理，不恢复测量")
        self.run_status_changed(self.run_status_text())
        return True

    def _on_instrument_recovery_result(self, succeeded: object) -> None:
        if self._recovery_worker is not None:
            self._recovery_succeeded = succeeded is True
            self._recovery_error = "" if self._recovery_succeeded else "仪器恢复结果无法判定"

    def _on_instrument_recovery_error(self, message: str) -> None:
        if self._recovery_worker is not None:
            self._recovery_succeeded = False
            self._recovery_error = message

    def _on_instrument_recovery_stopped(self, reason: str) -> None:
        if self._recovery_worker is not None:
            self._recovery_succeeded = False
            self._recovery_error = f"恢复连接已取消: {reason}"

    def _on_instrument_recovery_finished(self) -> None:
        worker = self._recovery_worker
        if worker is None:
            return
        failed_port = getattr(worker, "unreleased_port", None)
        if failed_port is not None:
            self._remember_unreleased_port(failed_port)
            worker.unreleased_port = None
        self._recovery_worker = None
        if not self._recovery_succeeded and not self._recovery_error:
            self._recovery_error = "仪器恢复线程未返回明确的安全清理结果"
        if self._recovery_error:
            self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self._log("恢复仪器连接后仍未完成清理: " + self._recovery_error)
            self._warn("恢复仪器连接失败", self._recovery_error)
            self.run_status_changed(self.run_status_text())
            return
        # 新会话已经确认实际仪器安全；旧失效会话再尽力释放 transport，不因旧引用
        # 关闭失败重新把已经确认安全的设备判为未知。
        for port in tuple(self._unreleased_ports):
            errors = close_instrument_port(port)
            if errors:
                self._log("恢复后释放旧仪器会话未确认: " + describe_cleanup_errors(errors))
        self._unreleased_ports.clear()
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
        if not self._unreleased_ports and self._pending_run is None:
            return self._state is not RunFlowState.MANUAL_CLEANUP_REQUIRED
        remaining = []
        for port in list(self._unreleased_ports):
            retry = getattr(port, "retry_held_power_shutdown", None)
            try:
                if retry is not None:
                    retry()
                errors = close_instrument_port(port)
            except (RuntimeError, OSError, ValueError) as error:
                errors = (error,)
            if errors:
                remaining.append(port)
                self._log(
                    "未决仪器清理仍失败: " + describe_cleanup_errors(errors)
                )
        self._unreleased_ports = remaining
        if not remaining and self._state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            if not self.abandon_pending_run():
                return False
            if self.prepared_run is not None:
                self._set_state(RunFlowState.RECONNECT_REQUIRED)
            else:
                self._set_state(RunFlowState.CONFIGURING)
        return not remaining

    def instrument_worker_running(self) -> bool:
        workers = (self.instrument_worker, self._recovery_worker)
        return any(worker is not None and worker.isRunning() for worker in workers)

    def has_instrument_worker(self) -> bool:
        """是否仍持有连接或恢复 worker 引用（运行中，或已跑完但尚未收尾）。

        只判断“是否在运行”会漏掉一种状态：线程已经结束、引用还没清除，它可能带着
        未确认关闭的端口。窗口关闭必须先经停并收管这类 worker，不能因为
        :meth:`instrument_worker_running` 为 ``False`` 就跳过收尾。
        """
        return self.instrument_worker is not None or self._recovery_worker is not None

    def _on_connection_thread_finished(self) -> None:
        """只由真正的 QThread.finished 触发正常收尾。"""
        if self._connection_shutdown_waiting:
            return
        worker = self.instrument_worker
        if worker is not None:
            self._cleanup_connection_worker(worker, report_unreported=True, thread_exited=True)

    def _cleanup_connection_worker(self, worker, *, report_unreported: bool = False, thread_exited: bool = False) -> bool:
        """线程确认退出后的唯一收尾入口；端口所有权先于 Qt 对象所有权。

        顺序固定为：收管 unreleased port → 取走并关闭未提交 handoff → unbind →
        清引用/cleanup → deleteLater。未报告业务终态的 FINALIZING 事务按失败处理；
        已提交或已补偿状态只做资源清理。返回 ``False`` 时线程仍未退出，调用方必须
        保留 binding 与 worker 引用供重试。cleanup 抛错时同样保留 worker 与 cleanup，
        但生命周期绑定已经失效，后续停止/关窗入口可以安全重试。
        """
        if worker is not self.instrument_worker:
            return True
        if not thread_exited and worker.isRunning():
            return False
        self._adopt_worker_port(worker)
        take_port = getattr(type(worker), "take_handoff_port", None)
        port = take_port(worker) if take_port is not None else None
        if port is not None:
            # 已提交端口由 instrument_ctrl 持有，不在 worker 中，绝不会误关。
            self._close_and_record(port)
        if report_unreported and self._state is RunFlowState.FINALIZING:
            self._abort_finalization("连接线程结束但未报告终态")
        cleanup = self._connection_cleanup
        lifecycle = self._connection_thread_lifecycle
        cleaned = False
        try:
            if cleanup is not None:
                cleanup()
            cleaned = True
        finally:
            if lifecycle is not None:
                lifecycle.disconnect()
            if not cleaned:
                self._connection_cleanup_pending = True
        self._connection_cleanup_pending = False
        self._connection_cleanup = None
        self._connection_thread_lifecycle = None
        self.instrument_worker = None
        if isinstance(worker, QObject):
            worker.deleteLater()
        return True

    def _adopt_worker_port(self, worker) -> bool:
        """只收管指定 worker 的未确认端口，避免旧 worker 误取新 worker 的资源。"""
        port = vars(worker).get("unreleased_port") if worker is not None else None
        if port is None:
            return False
        self._remember_unreleased_port(port)
        worker.unreleased_port = None
        self._log("工作线程未能确认关闭仪器端口；已登记为未决清理")
        return True

    def stop_instrument_worker(self, timeout_ms: int = 5000) -> bool:
        """有界停止；超时保留绑定，成功后丢弃迟到业务回调再收尾。

        正常结束由 ``QThread.finished`` 按 GUI 队列顺序交付结果；主动停止/关窗
        代表用户不再接受本次连接，因此不能先消费排队的 result 再提交运行。
        """
        worker = self.instrument_worker
        if worker is None and self._recovery_worker is None:
            return True
        self._connection_shutdown_waiting = True
        try:
            if worker is not None:
                worker.stop()
                if not worker.wait(timeout_ms):
                    self._log("仪器连接线程未能在关闭期限内停止")
                    return False
                if not self._cleanup_connection_worker(
                    worker, report_unreported=True, thread_exited=True
                ):
                    return False
            recovery = self._recovery_worker
            if recovery is not None:
                recovery.stop()
                if not recovery.wait(timeout_ms):
                    self._log("仪器恢复线程未能在关闭期限内停止")
                    return False
                self._adopt_worker_port(recovery)
                self._recovery_error = (
                    getattr(recovery, "error_message", "") or self._recovery_error
                )
                if getattr(recovery, "succeeded", False) and not self._recovery_error:
                    self._recovery_succeeded = True
                    self._on_instrument_recovery_finished()
                else:
                    self._recovery_worker = None
            return True
        finally:
            self._connection_shutdown_waiting = False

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
    "RunFlowState",
    "close_instrument_port",
    "describe_cleanup_errors",
    "settle_instrument_stage",
]
