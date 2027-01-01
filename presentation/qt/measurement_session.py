"""测量会话门面。

页面通过本入口查询运行、启动条件、阶段结果作用域和归档位置，不分别读取配置、
正式/仿真内部状态或仪器端口。正式运行与仿真运行返回同一种 ``PreparedRun`` 契约。

本模块只做查询与页面意图转接：会话提交仍归最终化/仿真事务，端口所有权仍归
``InstrumentPortManager``。测量结束后的阶段结算与关闭顺序保持原语义。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from application.ports.stage_result_adoption import ExternalStageResultAdoptionPort
from application.run_service import RunNotResumable
from application.run_stages import stage_start_block_reason
from domain.run.models import TERMINAL_RUN_STATUSES, normalize_artifact_path

from .measurement_state import MeasurementKind, MeasurementStatus
from .run_flow_state import RunFlowState
from .simulation_session import SimulationSession

_MEASUREMENT_KINDS = frozenset(
    {
        MeasurementKind.CABLE_LOSS,
        MeasurementKind.DRIVER_MAPPING,
        MeasurementKind.AMPLIFIER,
    }
)


@dataclass(frozen=True)
class StageReport:
    """一次 manifest 读取得到的阶段状态与开始门禁。

    页面刷新阶段条同时需要“各阶段状态”与“当前可开始原因”。两者来自同一份
    manifest 快照，不能为每个阶段重复读取文件。
    """

    statuses: Mapping[str, str]
    block_reasons: Mapping[str, str | None]


class MeasurementSessionHost(Protocol):
    """协调器提供的运行身份、连接状态与反馈通道。"""

    prepared_run: Any
    instrument_ctrl: Any
    _state: RunFlowState
    _instrument_ports: Any
    test_config_page: Any
    _log: Callable[[str], Any]
    _error: Callable[[str], Any]

    def _set_state(self, state: RunFlowState) -> None: ...
    def has_unreleased_ports(self) -> bool: ...
    def instrument_recovery_in_progress(self) -> bool: ...
    def release_instrument_port(self) -> bool: ...


class MeasurementSession:
    """页面可见的稳定测量会话入口，不拥有运行、端口或 worker。"""

    def __init__(
        self,
        *,
        host: MeasurementSessionHost,
        simulation: SimulationSession,
        controller: Any,
        config_path_provider: Callable[[], str | Path],
        stage_result_adoption_factory: Callable[
            [Any], ExternalStageResultAdoptionPort
        ]
        | None,
    ) -> None:
        if not callable(config_path_provider):
            raise TypeError("config_path_provider 必须可调用")
        self._host = host
        self._simulation = simulation
        self._controller = controller
        self._config_path_provider = config_path_provider
        self._stage_result_adoption_factory = stage_result_adoption_factory

    # ---- 统一运行契约与启动门禁 ----

    @property
    def prepared_run(self) -> Any:
        """当前已提交运行的只读查询；待提交运行不可见。"""
        return self._host.prepared_run

    def measurement_config_path(self) -> str:
        """返回本次运行的冻结硬件快照路径；仿真运行只返回页面命令元数据。"""
        if self.is_simulated_run_active():
            return str(self._config_path_provider())
        run = self._host.prepared_run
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

    def resolve_measurement_run(self) -> Any:
        """返回当前可测量运行；待提交运行和未确认清理的端口永不可见。"""
        if self._simulation.is_mock_mode() and not self.is_simulated_run_active():
            self._host._error(
                "当前为 Mock 仿真配置，尚未进入仿真运行；请先点击“连接仪器”"
            )
            return None
        if self._host.has_unreleased_ports() or self._host._state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            self._host._error(
                "存在未完成的仪器清理：请在现场确认仪器已断开后重试清理，"
                "清理完成前不能开始测量"
            )
            return None
        run = self._host.prepared_run
        if run is None:
            self._host._error("尚未创建执行会话：请先在“测试配置”页点击“连接仪器”")
            return None
        if self._host.instrument_ctrl is None:
            self._host._error("请先重新连接仪器；上一次连接或测量结束后端口已安全释放")
            return None
        if self._host._state is not RunFlowState.CONNECTED:
            self._host._error(
                "当前不在已连接的测量会话中；请先点击“连接仪器”后再开始测量"
            )
            return None
        try:
            self.measurement_config_path()
        except RunNotResumable as failure:
            self._host._error(str(failure))
            return None
        return run

    def resolve_measurement_session(self) -> Any:
        """统一会话入口：Mock 配置必须先进入仿真，正式/仿真均返回运行契约。"""
        if self._simulation.is_mock_mode() and not self.is_simulated_run_active():
            self._host._error("Mock 仿真配置尚未进入仿真运行；请先点击“连接仪器”")
            return None
        return self.resolve_measurement_run()

    def measurement_session_ready(self) -> bool:
        """最终动作已提交一致会话，且没有未确认清理的端口。

        与 :meth:`resolve_measurement_run` 保持同一放行结论：存在未决清理时即使状态
        仍是 ``CONNECTED``（例如取消后迟到端口收管），页面也不能展示为可开始。
        """
        if self._simulation.is_mock_mode() and not self.is_simulated_run_active():
            return False
        return (
            self._host._state is RunFlowState.CONNECTED
            and not self._host.has_unreleased_ports()
        )

    def measurement_entry_message(self) -> str:
        if self.is_simulated_run_active():
            context = self._simulation.context
            return (
                f"仿真运行 {context.run_id} 已就绪：只从 readings.json "
                "读取仪器读数，不连接真实仪器"
            )
        return "所有仪器连接成功！"

    def measurement_stage_start_reason(self, stage: str) -> str | None:
        run = self._host.prepared_run
        if run is None:
            return None
        try:
            manifest = run.run_repository.load_manifest(run.run_id)
            return stage_start_block_reason(manifest, stage)
        except (OSError, ValueError, KeyError, TypeError) as error:
            return f"无法确认测量阶段状态：{error}"

    # ---- 页面使用的会话查询 ----

    def is_simulated_run_active(self) -> bool:
        return self._simulation.context is not None

    def is_mock_mode(self) -> bool:
        return self._simulation.is_mock_mode()

    def load_stage_statuses(self) -> dict[str, str]:
        """读取当前运行阶段状态；页面不直接访问运行仓储。"""
        run = self._host.prepared_run
        manifest = run.run_repository.load_manifest(run.run_id)
        return {key: record.status for key, record in manifest.stages.items()}

    def stage_report(self, stages: Iterable[str]) -> StageReport:
        """一次读取 manifest，同时返回阶段状态与指定阶段的开始门禁。"""
        run = self._host.prepared_run
        manifest = run.run_repository.load_manifest(run.run_id)
        return StageReport(
            statuses={
                key: record.status for key, record in manifest.stages.items()
            },
            block_reasons={
                stage: stage_start_block_reason(manifest, stage)
                for stage in stages
            },
        )

    def current_result_paths(self) -> Any:
        return self._simulation.current_result_paths()

    def current_result_query(self) -> Any:
        return self._simulation.current_result_query()

    def current_run_id(self) -> str | None:
        """无副作用的纯查询；归档展示不能复用会弹错误对话框的运行解析。"""
        run = self._host.prepared_run
        run_id = getattr(run, "run_id", None)
        return run_id if isinstance(run_id, str) and run_id.strip() else None

    def amplifier_driver_mode(self) -> bool:
        """优先读取已冻结运行，连接前回退到配置页当前选择。"""
        run = self._host.prepared_run
        if run is not None:
            configuration = getattr(run, "configuration", None)
            plan = getattr(configuration, "test_plan", None)
            if plan is not None:
                return bool(getattr(plan, "driver_enabled", False))
        page = self._host.test_config_page
        if page is not None:
            return bool(page.driver_mode_requested())
        return False

    def run_status_text(self) -> str:
        if self._host.instrument_recovery_in_progress():
            return "当前执行: 正在恢复仪器连接并清理…"
        if self._host._state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            return "当前执行: 仪器清理未完成；通信正常可重试清理，掉线可恢复连接并清理"
        context = self._simulation.context
        if context is not None:
            suffix = (
                "（端口已释放，需重连仿真运行）"
                if self._host._state is RunFlowState.RECONNECT_REQUIRED
                else "（不连接真实仪器）"
            )
            return f"当前执行: 仿真运行 {context.run_id} {suffix}"
        snapshot_name = self._simulation.mock_snapshot_name
        if snapshot_name is not None:
            return f"当前执行: 未连接（Mock 仿真配置 {snapshot_name}）"
        run = self._host.prepared_run
        run_id = getattr(run, "run_id", None) if run is not None else None
        return "当前执行: 未连接" if run_id is None else "当前执行会话已就绪"

    # ---- 外部阶段结果采用 ----

    def adopt_external_stage_result(
        self,
        stage: str,
        path: str,
        *,
        digest: Any,
        consumer: str,
    ) -> bool | None:
        run = self._host.prepared_run
        if run is None:
            return None
        manifest = run.run_repository.load_manifest(run.run_id)
        if manifest.status in TERMINAL_RUN_STATUSES:
            return None
        factory = self._stage_result_adoption_factory
        if factory is None:
            raise RuntimeError("未注入外部阶段结果采用端口，不能修改运行阶段记录")
        adopter = factory(self.current_result_paths())
        return adopter.adopt(run, stage, path, digest=digest, consumer=consumer)

    # ---- 归档定位 ----

    def archival_location(
        self, run_id: str, relative_path: str | None = None
    ) -> str | None:
        run = self._host.prepared_run
        if run is None or getattr(run, "run_id", None) != run_id:
            self._host._log(
                f"归档结果属于运行 {run_id}，当前运行不是它；请在“历史运行”页查看"
            )
            return None
        directory = getattr(run, "run_directory", None)
        if directory is None or not str(directory).strip():
            self._host._log(f"运行 {run_id} 没有可定位的运行目录")
            return None
        base = Path(str(directory))
        if relative_path is None:
            return str(base)
        try:
            normalized = normalize_artifact_path(relative_path)
        except ValueError as error:
            self._host._log(f"归档产物路径不合法: {error}")
            return None
        return str(base.joinpath(*normalized.split("/")))

    # ---- 测量结束后的端口结算 ----

    def release_port_after_measurement(self) -> bool:
        """成功阶段结算后复用；其余状态关闭，失败保留人工清理事实。"""
        state = getattr(self._controller, "state", None)
        if getattr(state, "kind", None) not in _MEASUREMENT_KINDS:
            return True
        if getattr(state, "status", None) is MeasurementStatus.COMPLETED:
            settled = self._host._instrument_ports.settle_current_port()
            if settled is not None:
                return settled
        released = self._host.release_instrument_port()
        if not released or self._host.has_unreleased_ports():
            self._host._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            return False
        if self._host.prepared_run is not None:
            self._host._set_state(RunFlowState.RECONNECT_REQUIRED)
        return True


__all__ = ["MeasurementSession", "StageReport"]
