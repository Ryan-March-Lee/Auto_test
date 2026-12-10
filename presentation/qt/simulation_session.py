"""仿真会话事务。

本模块唯一持有 Mock 快照身份与已提交的仿真上下文，编排命名快照加载门禁、Mock
查询、规范化、装配、端口接管、原子提交、发布失败回滚、重连与放弃。它只消费应用层
仿真端口与表现层配置编辑控制器，不直接访问页面，也不创建仓储、worker 或硬件端口。

提交顺序固定为“先接管端口，再发布运行身份”。发布段的页面反馈可能失败，因此
提交前先记录会话、配置与页面副本；回滚直接恢复这些事实，不依赖可能失败的刷新
回调。仿真与正式会话严格互斥，未提交运行始终通过仿真撤销端口补偿。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from application.dto.measurement_results import MeasurementType
from application.errors import ConfigurationError
from application.inputs.mock_scenario import load_mock_scenario
from application.mock_configuration_matcher import (
    MockConfigurationMatcher,
    is_mock_configuration_name,
)
from application.ports.simulation import (
    SimulationDiscardPort,
    SimulationPortFactory,
    SimulationPreparationPort,
)

from .configuration_editing import ConfigurationEditingController
from .instrument_port_lifecycle import InstrumentPortManager
from .run_flow_state import RunFlowState
from .run_session_state import RunSessionState
from .simulated_run import SimulatedRunContext

_MOCK_MEASUREMENT_TYPES = (
    MeasurementType.CABLE_LOSS,
    MeasurementType.DRIVER_POWER_MAPPING,
    MeasurementType.AMPLIFIER,
)


class SimulationHost(Protocol):
    """协调器提供的页面反馈、会话查询与端口交接。"""

    _state: RunFlowState
    _log: Callable[[str], Any]
    _warn: Callable[[str, str], Any]
    paths: Any
    gui_data_service: Any

    def _set_state(self, state: RunFlowState) -> None: ...
    def _measurement_is_active(self) -> bool: ...
    def _refuse_while_measuring(self, title: str) -> bool: ...
    def _should_reconnect(self) -> bool: ...
    def has_unreleased_ports(self) -> bool: ...
    def accept_instrument_controller(self, port: Any, *, run: Any = None) -> bool: ...
    def release_instrument_port(self) -> bool: ...
    def run_status_text(self) -> str: ...
    def run_status_changed(self, text: str) -> None: ...
    def _enter_manual_cleanup(self, reason: str) -> None: ...
    def _refresh_run_status_safely(self) -> None: ...


class SimulationSession:
    """Mock 身份与仿真运行上下文的所有者及事务入口。"""

    def __init__(
        self,
        *,
        host: SimulationHost,
        session: RunSessionState,
        ports: InstrumentPortManager,
        configuration: ConfigurationEditingController,
        preparation: SimulationPreparationPort,
        discard: SimulationDiscardPort,
        port_factory: SimulationPortFactory,
        mock_paths: Any,
    ) -> None:
        self._host = host
        self._session = session
        self._ports = ports
        self._configuration = configuration
        self._preparation = preparation
        self._discard = discard
        self._port_factory = port_factory
        self._mock_paths = mock_paths
        self._mock_snapshot_name: str | None = None
        self._simulated_run: SimulatedRunContext | None = None

    @property
    def context(self) -> SimulatedRunContext | None:
        return self._simulated_run

    @property
    def mock_snapshot_name(self) -> str | None:
        return self._mock_snapshot_name

    def set_mock_snapshot_name(self, name: str | None) -> None:
        """登记命名快照的 Mock 身份；不创建运行。"""
        self._mock_snapshot_name = name

    def is_mock_mode(self) -> bool:
        return self._mock_snapshot_name is not None or self._simulated_run is not None

    def formal_session_active(self) -> bool:
        """正式/仿真执行会话是否仍占用运行、端口或最终化状态。"""
        return (
            self._session.prepared_run is not None
            or self._session.background_run is not None
            or self._ports.current_port is not None
            or self._session.pending_run is not None
            or self._simulated_run is not None
            or self._host._state
            in (
                RunFlowState.CONNECTED,
                RunFlowState.RECONNECT_REQUIRED,
                RunFlowState.FINALIZING,
                RunFlowState.MANUAL_CLEANUP_REQUIRED,
            )
        )

    def current_result_paths(self) -> Any:
        if self._simulated_run is not None:
            return self._simulated_run.paths
        return self._host.paths

    def current_result_query(self) -> Any:
        if self._simulated_run is not None:
            return self._simulated_run.results
        return self._host.gui_data_service.results

    def clear_identity(self) -> None:
        """清除仿真身份；正式运行身份仍由会话门面单独清理。"""
        self._simulated_run = None
        self._mock_snapshot_name = None

    def on_named_configuration_loaded(self, mock_name: str | None) -> None:
        """命名快照回填成功后发布 Mock 身份；不创建运行。"""
        self._mock_snapshot_name = mock_name
        if mock_name is not None:
            self._host._set_state(RunFlowState.CONFIGURING)

    def load_named_configuration(
        self,
        path: str | Path,
        *,
        display_name: str | None = None,
        prepare_projection: Callable[[dict[str, Any]], None] | None = None,
    ) -> bool:
        """在会话互斥门禁通过后加载命名快照，只更新编辑草稿。"""
        self._configuration.last_load_error = None
        mock_name = (
            display_name.strip() if is_mock_configuration_name(display_name) else None
        )
        if self._simulated_run is not None:
            failure = ConfigurationError(
                "当前处于仿真运行；请先返回欢迎页结束会话，再加载配置快照"
            )
            self._configuration.last_load_error = failure
            self._host._log(f"加载配置失败: {failure}")
            self._host._warn("加载配置失败", str(failure))
            return False
        if mock_name is not None and self.formal_session_active():
            failure = ConfigurationError(
                "当前仍有正式执行会话；请先返回欢迎页结束会话，再加载 Mock 仿真配置"
            )
            self._configuration.last_load_error = failure
            self._host._log(f"加载配置失败: {failure}")
            self._host._warn("加载配置失败", str(failure))
            return False
        if self._host._refuse_while_measuring("加载配置失败"):
            self._configuration.last_load_error = RuntimeError("测量正在运行，不能加载配置")
            return False
        loaded = self._configuration.load_named_configuration(
            path,
            mock_name=mock_name,
            prepare_projection=prepare_projection,
        )
        if loaded and self._mock_snapshot_name is not None:
            self._host._log(
                "已加载 Mock 仿真配置；点击“连接仪器”进入仿真运行，"
                "只在仿真数据根创建运行，不会打开 VISA 或改写正式结果目录"
            )
        return loaded

    def enter(self) -> bool:
        """规范化 → 校验 → 装配 → 端口接管 → 原子提交。"""
        if self._simulated_run is not None:
            self._host._log("当前已在仿真运行中；重复连接不会创建第二个运行")
            return False
        if self._host._measurement_is_active():
            self._host._refuse_while_measuring("无法进入仿真运行")
            return False
        if self._host.has_unreleased_ports() or self._host._state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            self._host._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self._host._warn(
                "无法进入仿真运行",
                "存在未完成的仪器清理；请在现场确认仪器已断开并重试清理后再进入",
            )
            return False
        if self._session.pending_run is not None or self._host._state is RunFlowState.FINALIZING:
            self._host._log("最终动作正在进行；完成或取消后才能进入仿真运行")
            return False
        if self.formal_session_active():
            message = "当前仍有执行会话；请先返回欢迎页再进入仿真运行"
            self._host._log(message)
            self._host._warn("无法进入仿真运行", message)
            return False
        snapshot_name = self._mock_snapshot_name
        if snapshot_name is None:
            self._host._log("未加载 Mock 配置，不能进入仿真运行")
            return False
        if not self._configuration.validate_configuration():
            self._host._log("Mock 配置校验失败：未进入仿真运行")
            return False
        candidate: dict[str, Any] | None = None
        assembly = None
        try:
            candidate = self._configuration.author_current_draft()
            if self._mock_paths is None:
                raise ConfigurationError("未装配 Mock 数据路径服务，不能进入仿真运行")
            scenarios = tuple(
                load_mock_scenario(
                    self._mock_paths.require_scenario_path_for(kind.value),
                    expected_measurement_type=kind,
                )
                for kind in _MOCK_MEASUREMENT_TYPES
            )
            match = MockConfigurationMatcher(scenarios).match(snapshot_name, candidate)
            assembly = self._preparation.prepare(
                candidate,
                match,
                mock_paths=self._mock_paths,
                paths=self._host.paths,
            )
        except (ConfigurationError, OSError, RuntimeError, TypeError, ValueError, KeyError) as failure:
            self._host._log(f"无法进入仿真运行: {failure}")
            self._host._warn(
                "无法进入仿真运行",
                f"Mock 配置或仿真数据不可用，未创建运行: {failure}",
            )
            return False
        return self.commit(assembly, candidate)

    def commit(self, assembly: Any, candidate: dict[str, Any]) -> bool:
        """先接管端口，再一次性发布会话、配置与页面状态。"""
        if assembly is None or candidate is None:
            self._host._log("仿真运行装配结果缺失；未提交")
            return False
        try:
            snapshot = self._capture_commit_state()
        except (AttributeError, RuntimeError, TypeError, ValueError) as failure:
            if not self._discard_assembly(assembly):
                self._host._enter_manual_cleanup("仿真运行提交前快照失败且清理未完成")
            self._host._log(f"记录仿真运行提交前状态失败: {failure}")
            self._host._warn("无法进入仿真运行", f"提交前状态不可记录: {failure}")
            return False
        try:
            context = SimulatedRunContext.from_assembly(
                assembly, port_factory=self._port_factory
            )
        except (ConfigurationError, OSError, RuntimeError, TypeError, ValueError) as failure:
            if not self._discard_assembly(assembly):
                self._host._enter_manual_cleanup("仿真运行上下文不可用且清理未完成")
            self._host._log(f"构建仿真运行上下文失败: {failure}")
            self._host._warn("无法进入仿真运行", f"仿真端口不可用: {failure}")
            return False
        if not self._host.accept_instrument_controller(context.port):
            discarded = self._discard_assembly(assembly)
            self._host._log("仿真端口交接失败；本次运行未提交")
            if not discarded or self._host.has_unreleased_ports():
                self._host._enter_manual_cleanup("仿真端口交接失败且清理未完成")
            return False
        try:
            if self._session.pending_run is not None:
                raise RuntimeError("仿真提交前存在正式待提交运行")
            self._session.prepared_run = assembly.prepared_run
            self._session.background_run = assembly.prepared_run
            self._session.saved_configuration_pending = False
            self._session.finish_reconnect()
            self._session.connection_cancelling = False
            self._simulated_run = context
            self._configuration.config = candidate
            self._configuration.push_config_to_pages()
            self._configuration.sync_page_read_only(
                self._configuration.simulation_read_only_reason()
            )
            self._host._set_state(RunFlowState.CONNECTED)
            self._host.run_status_changed(self._host.run_status_text())
        except Exception as failure:  # noqa: BLE001 - 提交必须整体成功或整体回滚
            self._rollback_commit(snapshot, assembly, failure)
            return False
        self._host._log(
            f"已进入仿真运行 {context.run_id}；运行目录: "
            f"{self._session.prepared_run.run_directory}；冻结读数 "
            f"{len(context.readings)} 个阶段，不连接真实仪器"
        )
        return True

    def _capture_commit_state(self) -> dict[str, Any]:
        return {
            **self._session.capture_identity(),
            "simulated_run": self._simulated_run,
            "mock_snapshot_name": self._mock_snapshot_name,
            "editing": self._configuration.capture_editing_state(),
            "state": self._host._state,
        }

    def _rollback_commit(
        self, snapshot: Mapping[str, Any], assembly: Any, failure: BaseException
    ) -> None:
        """恢复事实并补偿资源；不调用可能正是失败来源的刷新回调。"""
        self._session.restore_identity(snapshot)
        self._simulated_run = snapshot["simulated_run"]
        self._mock_snapshot_name = snapshot["mock_snapshot_name"]
        self._configuration.restore_editing_state(snapshot["editing"])
        self._host._state = snapshot["state"]
        released = self._host.release_instrument_port()
        discarded = self._discard_assembly(assembly)
        if not released or not discarded or self._host.has_unreleased_ports():
            self._host._enter_manual_cleanup("仿真运行提交失败且清理未完成")
        else:
            self._host._refresh_run_status_safely()
        self._host._log(f"仿真运行提交失败，已回滚到进入前状态: {failure}")
        self._host._warn(
            "无法进入仿真运行",
            f"运行未提交，界面已恢复到进入前状态: {failure}",
        )

    def reconnect(self) -> bool:
        """只按同一份冻结读数重建端口，不保存、不创建运行。"""
        context = self._simulated_run
        if context is None:
            return False
        if context.prepared_run is not self._session.prepared_run:
            self._host._log("仿真上下文与当前正式会话身份不一致；拒绝重建端口")
            self._host._warn("仿真重连失败", "当前会话身份已变化，请返回欢迎页重新进入")
            return False
        if self._host._state is RunFlowState.CONNECTED and self._ports.current_port is not None:
            self._host._log("当前已在仿真运行中；重复连接不会创建第二个运行")
            return False
        if not self._host._should_reconnect():
            self._host._log("仿真运行当前不在可重连状态；请返回欢迎页重新进入")
            return False
        try:
            rebuilt = context.with_new_port()
        except (ConfigurationError, OSError, RuntimeError, TypeError, ValueError) as failure:
            self._host._log(f"重建仿真端口失败: {failure}")
            self._host._warn("仿真重连失败", str(failure))
            return False
        if not self._host.accept_instrument_controller(rebuilt.port):
            self._host._log("仿真端口重建后交接失败")
            if self._host.has_unreleased_ports():
                self._host._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            else:
                self._host._set_state(RunFlowState.RECONNECT_REQUIRED)
            return False
        self._simulated_run = rebuilt
        self._session.finish_reconnect()
        self._host._state = RunFlowState.CONNECTED
        self._host._refresh_run_status_safely()
        self._host._log(
            f"已用同一份冻结读数重建仿真端口: {rebuilt.run_id}；未创建新运行"
        )
        return True

    def _discard_assembly(self, assembly: Any) -> bool:
        try:
            outcome = self._discard.discard(assembly)
        except (ConfigurationError, OSError, RuntimeError, TypeError, ValueError) as failure:
            self._host._log(f"撤销仿真运行失败: {failure}")
            self._host._warn(
                "仿真运行清理失败",
                "本次未提交的仿真运行目录可能仍存在；请人工检查仿真数据根",
            )
            return False
        if not outcome.ok:
            self._host._log(outcome.describe())
            self._host._warn(
                "仿真运行清理失败",
                outcome.describe() + "；请人工检查仿真数据根后再继续",
            )
            return False
        return True


__all__ = ["SimulationHost", "SimulationSession"]
