"""正式运行最终化事务。

事务只编排已有的会话状态、仪器端口与 worker 管理器，不创建仓储、worker 或硬件
端口。保存、释放旧端口、冻结、连接、提交与补偿共享单一提交点和单一补偿入口；
重连不保存配置、不创建运行，复用运行失败只清引用并保留运行目录。

配置编辑与运行准备分别作为显式依赖注入；宿主只提供页面反馈与会话守卫，连接
worker 的校验和启动也由本事务持有。协调器保留稳定 API 作为兼容门面，仿真会话仍由
独立模块处理。
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from application.configuration_authoring import (
    ConfigurationAuthoringService,
    ConfigurationEditingDocument,
)
from application.dto.prepared_run import PreparedRun
from application.ports.run_preparation import RunPreparationPort
from application.run_service import RunNotDiscardable, RunNotResumable, discard_unstarted_run

from .configuration_editing import ConfigurationEditingController
from .instrument_port_lifecycle import InstrumentPortManager
from .instrument_worker_manager import InstrumentWorkerManager
from .run_flow_state import RunFlowState
from .run_session_state import RunSessionState


def _configuration_status(config: Any) -> Any:
    """返回配置文档的版本分类状态；非映射或分类失败返回 ``None``。"""
    if not isinstance(config, Mapping):
        return None
    try:
        classification = ConfigurationAuthoringService().classify_version(config)
    except (TypeError, ValueError):
        return None
    status = getattr(classification, "status", None)
    return getattr(status, "value", status)


def _configuration_semantics(config: Any) -> Any:
    """返回当前版本配置文档的语义快照，供运行上下文复用比较。"""
    if _configuration_status(config) != "current":
        return None
    try:
        return ConfigurationAuthoringService().author_document(
            ConfigurationEditingDocument.from_mapping(config)
        )
    except (TypeError, ValueError):
        # 无法按当前 schema 编写时语义不可判定；不影响已经成功的配置保存。
        return None


def _configurations_equivalent(left: Any, right: Any) -> bool:
    """两份配置是否语义相同；任一方无法编写时返回 ``False``。"""
    left_semantics = _configuration_semantics(left)
    if left_semantics is None:
        return False
    return left_semantics == _configuration_semantics(right)


class FinalizationHost(Protocol):
    """协调器提供的页面反馈与会话守卫。"""

    _state: RunFlowState
    _log: Callable[[str], Any]
    _warn: Callable[[str, str], Any]
    _simulated_run: Any
    _mock_snapshot_name: str | None
    config_path: Any

    def _set_state(self, state: RunFlowState) -> None: ...
    def _refuse_while_measuring(self, title: str) -> bool: ...
    def is_mock_mode(self) -> bool: ...
    def _measurement_is_active(self) -> bool: ...
    def instrument_worker_running(self) -> bool: ...
    def has_instrument_worker(self) -> bool: ...
    def instrument_worker_owns_port(self) -> bool: ...
    def release_instrument_port(self) -> bool: ...
    def release_instrument_for_new_run(self) -> bool: ...
    def has_unreleased_ports(self) -> bool: ...
    def _finalize_simulated_run(self) -> bool: ...
    def _enter_simulated_run(self) -> bool: ...
    def _forget_session_run_identity(self) -> None: ...
    def _sync_page_read_only(self) -> str | None: ...
    def accept_instrument_controller(self, port: Any, *, run: Any = None) -> bool: ...
    def _adopt_worker_unreleased_port(self) -> bool: ...
    def run_status_text(self) -> str: ...
    def run_status_changed(self, text: str) -> None: ...


class RunFinalizationTransaction:
    """正式运行最终化事务；提交前运行身份与端口必须同时可见。"""

    def __init__(
        self,
        *,
        host: FinalizationHost,
        session: RunSessionState,
        ports: InstrumentPortManager,
        workers: InstrumentWorkerManager,
        configuration: ConfigurationEditingController,
        run_preparation: RunPreparationPort,
    ) -> None:
        if configuration is None:
            raise TypeError("最终化事务必须显式注入配置编辑控制器")
        if not all(callable(getattr(run_preparation, method, None)) for method in ("prepare", "load")):
            raise TypeError("最终化事务必须显式注入 RunPreparationPort")
        self._host = host
        self._session = session
        self._ports = ports
        self._workers = workers
        self._configuration = configuration
        self._run_preparation = run_preparation

    # ---- 状态发布与展示反馈边界 ----

    def _publish_state(
        self, state: RunFlowState, failure_label: str = "运行状态展示失败"
    ) -> None:
        """发布事务状态；页面刷新失败时仍把状态字段提交为事实。

        ``ApplicationCoordinator._set_state`` 先写状态字段再通知页面，因此页面回调
        失败时字段已经一致。自定义宿主可能先抛异常，这里再写一次字段并记录原因：
        运行身份、端口与补偿结论不能由展示层撤销。
        """
        try:
            self._host._set_state(state)
        except (AttributeError, RuntimeError, TypeError) as failure:
            self._host._state = state
            self._host._log(f"{failure_label}: {failure}")

    def _publish_safely(
        self, action: Callable[[], Any], failure_label: str
    ) -> bool:
        """提交后的展示动作失败只记录，不改变已经完成的事务结论。"""
        try:
            action()
        except (AttributeError, RuntimeError, TypeError) as failure:
            self._host._log(f"{failure_label}: {failure}")
            return False
        return True

    def on_configuration_persisted(self) -> None:
        """配置保存后仅更新旧运行上下文可能失效的标志，不创建或切换运行。"""
        run = self._session.prepared_run
        self._session.saved_configuration_pending = (
            run is not None
            and not _configurations_equivalent(
                getattr(run, "hardware_config", None), self._configuration.config
            )
        )

    def load_prepared_run(self, run_id: str) -> PreparedRun | None:
        """配置阶段：重新打开已有执行会话，不依赖 GUI 内存中的配置。"""
        if self._host.is_mock_mode():
            message = (
                "当前仍有 Mock 仿真配置或仿真运行；请先返回欢迎页结束会话，再重新打开正式运行"
            )
            self._host._log(message)
            self._host._warn("重新打开执行会话失败", message)
            return None
        if self._host._refuse_while_measuring("重新打开执行会话失败"):
            return None
        try:
            prepared = self._run_preparation.load(
                run_id, config_path=Path(self._host.config_path)
            )
        except Exception as failure:  # noqa: BLE001 - 加载失败必须留在界面，当前运行不变
            self._host._log(f"重新打开执行会话失败: {failure}")
            self._host._warn("重新打开执行会话失败", str(failure))
            return None
        # 两阶段提交：配置页回填成功前不切换当前运行、不释放旧端口、不更新状态。
        # 回填后仍可能因旧端口无法释放而失败，因此先记录编辑状态，失败时把页面
        # 恢复到调用前，避免界面展示一份从未生效的运行配置。
        try:
            editing_snapshot = self._configuration.capture_editing_state()
        except (AttributeError, RuntimeError, TypeError) as failure:
            self._host._log(
                f"重新打开执行会话 {prepared.run_id} 失败: "
                f"提交前编辑状态不可记录；当前会话保持不变: {failure}"
            )
            self._host._warn(
                "重新打开执行会话失败",
                "提交前编辑状态不可记录，运行未切换；请稍后重试",
            )
            return None
        if not self._configuration.apply_run_configuration(prepared):
            self._host._log(
                f"重新打开执行会话 {prepared.run_id} 失败: 配置页回填失败；"
                "当前会话保持不变"
            )
            self._host._warn(
                "重新打开执行会话失败",
                "配置页回填失败，运行未切换；请检查运行快照后重试",
            )
            return None
        if not self._host.release_instrument_for_new_run():
            self._configuration.restore_editing_state(editing_snapshot)
            self._host._log(
                f"重新打开执行会话 {prepared.run_id} 未生效: "
                "上一次连接的仪器未能安全释放；当前会话与配置页已保持不变"
            )
            self._host._warn(
                "重新打开执行会话未生效",
                "上一次连接的仪器未能完成安全清理；请在现场确认仪器已断开后重试",
            )
            return None
        self._session.prepared_run = prepared
        # 重新打开的执行上下文同时成为最新的后台候选：随后连接未变化配置时复用同一会话。
        self._session.background_run = prepared
        # 打开的是运行目录里的冻结快照，与内存草稿不存在“已保存但未建上下文”的差异。
        self._session.saved_configuration_pending = False
        # 打开的执行会话还没有端口：用户需要走“重新连接仪器”。
        self._publish_state(RunFlowState.RECONNECT_REQUIRED)
        self._host._log(
            f"已重新打开执行会话 {prepared.run_id}，运行目录: {prepared.run_directory}"
        )
        return prepared

    def connect_instruments(
        self, bind_signals: Callable[[Any], Callable[[], None]] | None = None
    ) -> bool:
        """重新连接当前已提交运行；不保存配置、不创建新运行。"""
        if self._host._refuse_while_measuring("仪器连接失败"):
            return False
        if self._host._simulated_run is not None:
            message = (
                "当前为仿真运行；不会连接真实仪器。"
                "端口释放后请点击“连接仪器”重建仿真端口，不会创建新运行"
            )
            self._host._log(message)
            self._host._warn("仪器连接失败", message)
            return False
        if self._host.is_mock_mode():
            message = "当前为 Mock 仿真配置；不会连接真实仪器"
            self._host._log(message)
            self._host._warn("仪器连接失败", message)
            return False
        run = self._session.prepared_run
        if run is None:
            self._host._log(
                "无法连接仪器: 尚未创建执行会话；请先在“测试配置”页点击“连接仪器”"
            )
            self._host._warn(
                "仪器连接失败", "尚未创建执行会话：请先在“测试配置”页点击“连接仪器”"
            )
            return False
        if self._ports.current_port is not None:
            self._host._log("当前已有连接的仪器端口；请先完成或取消当前连接流程再重新连接")
            return False
        if self._host._state is RunFlowState.FINALIZING:
            self._host._log("最终动作正在进行，忽略重复连接")
            return False
        return self.reconnect_current_run(bind_signals)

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
        if not self._host.release_instrument_port() or self._host.has_unreleased_ports():
            self._publish_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self._host._log(
                "返回欢迎页未生效：当前仪器端口未能确认安全释放；"
                "当前运行保持不变，端口已进入未决清理清单"
            )
            self._host._warn(
                "无法返回欢迎页",
                "当前仪器端口未能完成安全清理；请在现场确认仪器已断开并重试清理后再返回",
            )
            return False
        self._host._forget_session_run_identity()
        self._host._sync_page_read_only()
        self._publish_state(RunFlowState.DEVICE_SELECTION)
        # 状态可能本来就是 DEVICE_SELECTION：_set_state 会提前返回，运行状态文案
        # 必须在这里显式刷新，否则界面仍显示已清除的运行。展示失败只记录：会话身份
        # 已经清除，不能因为一次文案刷新把“已放弃”改写成失败。
        self._publish_safely(
            lambda: self._host.run_status_changed(self._host.run_status_text()),
            "已放弃运行会话，但状态文案刷新失败",
        )
        self._host._log("已放弃当前运行会话；运行目录与历史数据保持不变")
        return True

    def _session_abandon_blocker(self) -> str | None:
        """返回不允许放弃会话的原因；可以放弃时返回 ``None``。

        只读测量/连接状态、最终化事务与未决清理清单，不改动运行身份：调用方被
        拒绝后必须还能留在原流程继续操作。
        """
        if self._host._measurement_is_active():
            return "测量正在运行；请先结束或停止测量，再返回欢迎页"
        if self._host.instrument_worker_running():
            return "仪器连接仍在进行；请等待连接结束后再返回欢迎页"
        if self._host._state is RunFlowState.FINALIZING or self._session.pending_run is not None:
            return "最终动作正在进行；请先完成或取消当前最终动作，再返回欢迎页"
        if self._host.has_unreleased_ports() or self._host._state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            return "存在未完成的仪器清理；请在现场确认仪器已断开并完成清理后再返回欢迎页"
        return None

    def _refuse_session_abandon(self, reason: str) -> None:
        """报告拒绝原因；未决清理状态继续保持阻断。

        最终化事务有自己的状态机（由补偿路径收尾），这里不能把它改写成人工清理，
        否则连接结果回来时事务会被当成已取消。
        """
        self._host._log(f"未返回欢迎页：{reason}")
        self._host._warn("无法返回欢迎页", reason)
        if (
            self._host._state is not RunFlowState.FINALIZING
            and self._host.has_unreleased_ports()
        ):
            self._publish_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)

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
        if self._host._refuse_while_measuring("无法完成配置"):
            return False
        if self._host._state is RunFlowState.FINALIZING:
            self._host._log("最终动作正在进行，忽略重复提交")
            return False
        if self._workers.connection_cleanup_pending:
            self._host._warn(
                "无法完成配置",
                "上一次连接 worker 尚未完成清理；请重试关闭窗口后再连接",
            )
            return False
        if self._host.has_unreleased_ports() or self._host._state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            self._publish_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self._host._warn(
                "无法完成配置",
                "存在未完成的仪器清理；请在现场确认仪器已断开并重试清理后再提交",
            )
            return False
        if self._host._simulated_run is not None:
            return self._host._finalize_simulated_run()
        if self._host._mock_snapshot_name is not None:
            return self._host._enter_simulated_run()
        if self._should_reconnect():
            return self._start_reconnect(bind_signals)
        pending = self.prepare_pending_run()
        if pending is None:
            return False
        if not self._start_connection_worker(pending, bind_signals):
            if self._host._state is RunFlowState.FINALIZING:
                self._abort_finalization("连接检查未能启动")
            return False
        return True

    def prepare_pending_run(self):
        """事务步骤：校验、保存、释放旧端口并冻结待提交运行（不提交）。

        成功时 ``_pending_run`` 就绪、状态为 ``FINALIZING``，但 ``prepared_run``
        保持不变；连接检查成功前，测量页无法消费这份运行。
        """
        if self._host._refuse_while_measuring("无法完成配置"):
            return None
        if self._session.pending_run is not None:
            self._host._log("已存在未提交的待提交运行；请先完成或取消当前最终动作")
            return None
        if self._host.has_unreleased_ports() or self._host._state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            self._publish_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self._host._warn(
                "无法完成配置",
                "存在未完成的仪器清理；请在现场确认仪器已断开并重试清理后再提交",
            )
            return None
        page = self._configuration.test_config_page
        if page is None or not self._configuration.validate_configuration():
            self._host._log("配置校验失败：未保存配置，也未创建执行会话")
            return None
        if not self._save_configuration_for_finalize():
            return None
        if not self._release_previous_port_for_finalize():
            return None
        pending, created = self._freeze_pending_run()
        if pending is None:
            return None
        self._stage_pending_run(pending, created_here=created)
        self._publish_state(RunFlowState.FINALIZING)
        self._host._log(
            f"已冻结待提交运行 {pending.run_id}，运行目录: {pending.run_directory}"
        )
        return pending

    def _configuration_is_upgradable(self) -> bool:
        return _configuration_status(self._configuration.config) == "upgradable"

    def _reopen_migration_preview_for_gate(self) -> None:
        """保存/冻结版本门禁失败后重新发起或保留待确认预览入口。"""
        self._configuration.request_configuration_migration_preview()

    def _save_configuration_for_finalize(self) -> bool:
        """步骤：从页面读取完整配置并写入正式配置。失败不释放旧端口。"""
        self._configuration.update_configuration_from_ui()
        if not self._configuration.save_configuration():
            error = self._configuration.last_save_error
            if self._configuration_is_upgradable():
                self._reopen_migration_preview_for_gate()
                message = (
                    f"配置保存失败: {error}；版本门禁：配置版本 1.1 需先通过"
                    "升级预览确认后再保存或运行"
                )
            else:
                message = f"配置保存失败: {error}"
            self._host._log(message)
            self._host._warn("最终化失败", message)
            return False
        if self._configuration.configuration_editor is not None:
            self._configuration.configuration_editor.mark_clean()
            return True
        for page in (self._configuration.test_config_page, self._configuration.power_page):
            mark_clean = getattr(page, "mark_clean", None)
            if callable(mark_clean):
                mark_clean()
        return True

    def _release_previous_port_for_finalize(self) -> bool:
        """步骤：释放上一次连接的端口；失败进入未决清理并阻断本次事务。"""
        if self._host.release_instrument_for_new_run():
            return True
        self._publish_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self._host._log(
            "上一次连接的仪器未能安全释放；当前运行保持不变，"
            "端口已进入未决清理清单"
        )
        self._host._warn(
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
        self._session.register_pending(run, created_here=created_here)

    def _reusable_run_context(self) -> Any | None:
        """返回语义一致且运行契约仍可用的后台上下文；没有时返回 ``None``。

        只比较配置语义不够：运行目录或冻结硬件快照可能已被删除、篡改。复用前必须
        经过应用层的快照校验（``hardware_connection_path()``），否则要到下一次连接
        才发现快照不可用，甚至让补偿面对一个无法证明可用的运行。
        """
        for run in (self._session.background_run, self._session.prepared_run):
            if run is None:
                continue
            frozen = getattr(run, "hardware_config", None)
            if not _configurations_equivalent(frozen, self._configuration.config):
                continue
            if self._run_context_is_usable(run):
                return run
        return None

    def _run_context_is_usable(self, run: Any) -> bool:
        """运行契约是否仍可解析；不可用时只记录原因，不抛出。"""
        resolver = getattr(run, "hardware_connection_path", None)
        if not callable(resolver):
            self._host._log(
                f"运行 {getattr(run, 'run_id', run)} 没有硬件快照解析入口；"
                "不将其视为可复用的后台上下文"
            )
            return False
        try:
            resolver()
        except (RunNotResumable, OSError, ValueError) as failure:
            self._host._log(
                f"运行 {getattr(run, 'run_id', run)} 的冻结快照不可用；"
                f"不将其视为可复用的后台上下文: {failure}"
            )
            return False
        return True

    def _start_connection_worker(
        self,
        run: Any,
        bind_signals: Callable[[Any], Callable[[], None]] | None = None,
    ) -> bool:
        """事务步骤：按指定运行启动连接 worker；不提交运行或端口。"""
        if not self._workers.prepare_connection():
            return False
        if self._ports.has_unreleased_ports() or self._host._state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            self._publish_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self._host._warn(
                "仪器连接失败",
                "存在未完成的仪器清理；请在现场确认仪器已断开并重试清理后再连接",
            )
            return False
        if run is None:
            self._host._log(
                "无法连接仪器: 尚未创建执行会话；请先在“测试配置”页点击“连接仪器”"
            )
            self._host._warn(
                "仪器连接失败", "尚未创建执行会话：请先在“测试配置”页点击“连接仪器”"
            )
            return False
        self._host._log(
            f"使用已冻结的运行配置连接仪器: {getattr(run, 'run_id', run)}"
        )
        if self._configuration.is_dirty():
            self._host._log(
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
            self._host._log(f"无法连接仪器: {failure}")
            self._host._warn("仪器连接失败", str(failure))
            return False
        return self._workers.start_connection(run, bind_signals)

    def _freeze_pending_run(self):
        """步骤：把当前配置冻结为执行上下文；失败不切换当前运行。

        返回 ``(上下文, 是否本次新建)``；失败返回 ``(None, False)``。

        执行上下文只在“连接仪器”事务里创建。若已有语义一致且契约仍可用的后台上下文
        （例如上一次连接成功后保留的上下文），直接复用它，绝不为同一份配置再写第二个
        运行目录；``False`` 让补偿路径知道这份上下文不需要随连接失败删除。
        """
        reusable = self._reusable_run_context()
        if reusable is not None:
            self._session.background_run = reusable
            self._host._log(
                f"复用后台运行上下文 {getattr(reusable, 'run_id', reusable)}，"
                "不重复冻结执行上下文"
            )
            return reusable, False
        try:
            pending: PreparedRun = self._run_preparation.prepare(
                str(self._host.config_path),
                # 运行上下文必须是冻结快照：保存后界面继续编辑时不共享同一份嵌套字典。
                hardware_config=copy.deepcopy(self._configuration.config),
            )
        except Exception as failure:  # noqa: BLE001 - 建运行失败必须回到界面，且不得切换运行
            detail = str(failure)
            version_gate = self._configuration_is_upgradable() and (
                "旧版配置" in detail or "重新保存" in detail
            )
            if version_gate:
                self._reopen_migration_preview_for_gate()
                warning = (
                    f"{detail}；版本门禁：配置版本 1.1 需先通过升级预览"
                    "确认并重新保存后再连接仪器"
                )
                self._host._log(f"冻结待提交运行失败: {warning}")
            else:
                warning = detail
                self._host._log(f"冻结待提交运行失败: {detail}")
            # 最终化是用户明确要求的一次动作：失败必须弹到界面上。
            self._host._warn("最终化失败", warning)
            # 旧端口已在冻结前释放；旧运行若还在，只能通过重新连接继续。
            if self._session.prepared_run is not None:
                self._publish_state(RunFlowState.RECONNECT_REQUIRED)
            return None, False
        self._session.background_run = pending
        return pending, True

    def can_reconnect_current_run(self) -> bool:
        """最终入口是否只会重连当前执行会话。

        页面用它决定按钮文案：端口丢失后若用户又保存/加载了语义不同的配置，按钮
        必须回到“连接仪器”，否则用户会以为在重连旧会话，实际却丢掉刚保存的配置。
        """
        return self._should_reconnect()

    def _should_reconnect(self) -> bool:
        return (
            self._host._state is RunFlowState.RECONNECT_REQUIRED
            and self._session.prepared_run is not None
            and self._ports.current_port is None
            # 最近一次保存或加载的配置与当前执行会话语义不同：本次入口必须按当前
            # 配置重新冻结执行上下文，不能静默重连旧会话。
            and not self._session.saved_configuration_pending
        )

    def _start_reconnect(self, bind_signals: Callable[[Any], Callable[[], None]] | None) -> bool:
        """重连已有运行：不保存配置、不创建新运行，只提交新端口。"""
        if self._host._simulated_run is not None:
            # 仿真运行没有真实仪器可连接：重连只重建端口。
            return self._host._finalize_simulated_run()
        return self.reconnect_current_run(bind_signals)

    def reconnect_current_run(
        self, bind_signals: Callable[[Any], Callable[[], None]] | None = None
    ) -> bool:
        """正式运行快捷重连与最终化重连共用的唯一事务入口。"""
        run = self._session.prepared_run
        if run is None:
            self._host._warn("重新连接失败", "没有可重新连接的运行")
            return False
        self._session.reconnecting = True
        self._publish_state(RunFlowState.FINALIZING)
        self._host._log(f"重新连接运行 {getattr(run, 'run_id', run)} 的仪器")
        if not self._start_connection_worker(run, bind_signals):
            self._session.finish_reconnect()
            if self._host._state is RunFlowState.FINALIZING:
                self._publish_state(RunFlowState.RECONNECT_REQUIRED)
            return False
        return True

    def commit_finalization(self, controller: Any) -> bool:
        """连接成功：把新端口与 ``_pending_run`` 一次性提交为当前运行。

        新端口注入失败时关闭刚拿到的端口，并走失败补偿；调用方据此不要导航到
        测量区。
        """
        if self._workers.connection_shutdown_requested or (
            self._host._state is RunFlowState.FINALIZING and self._session.connection_cancelling
        ):
            target = self._session.prepared_run if self._session.reconnecting else self._session.pending_run
            self._ports.close_port(controller, run=target)
            self._abort_finalization("用户取消连接")
            return False
        if self._host._state is not RunFlowState.FINALIZING:
            self._host._log("没有进行中的最终动作；忽略迟到的端口提交")
            if not self._ports.close_port(
                controller, failure_message="迟到端口清理失败"
            ):
                self._publish_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            return False
        target = self._session.prepared_run if self._session.reconnecting else self._session.pending_run
        if target is None:
            self._ports.close_port(controller)
            self._abort_finalization("待提交运行缺失，不能提交端口")
            return False
        if not self._host.accept_instrument_controller(controller, run=target):
            self._abort_finalization("新端口交接失败")
            return False
        if not self._session.reconnecting:
            # 原子提交：端口已经就绪，此时才把待提交运行交给测量页。
            self._session.commit_pending()
        elif self._session.background_run is None:
            # 重连不覆盖更新的后台上下文：端口丢失后用户可能已经保存了另一份配置，
            # 静默把它换回旧运行会让最近一次保存失去对应的运行目录。
            self._session.background_run = target
        self._session.saved_configuration_pending = False
        self._session.finish_reconnect()
        self._publish_state(RunFlowState.CONNECTED)
        # 提交点是本事务的终点：此后页面反馈/日志失败只记录，不能再把已发布的
        # 运行身份与端口改写成“未提交”。
        self._publish_safely(
            lambda: self._host._log(
                f"已提交运行 {getattr(target, 'run_id', target)} 与仪器端口"
            ),
            "已提交运行与仪器端口，但提交日志写入失败",
        )
        return True

    def fail_finalization(self, reason: str = "") -> bool:
        """连接检查失败：关闭新端口、补偿待提交运行并标记后续状态。"""
        return self._abort_finalization(reason or "仪器连接失败")

    def request_connection_cancel(self) -> bool:
        """Record cancellation before asking the worker to stop handing off a port."""
        worker = self._workers.connection_worker
        if self._host._state is not RunFlowState.FINALIZING or worker is None or self._session.connection_cancelling:
            return False
        self._session.connection_cancelling = True
        return self._workers.request_connection_stop()

    def cancel_finalization(self, reason: str = "") -> bool:
        """用户取消最终动作：与失败补偿共用同一套清理，但不弹错误提示。"""
        return self._abort_finalization(reason or "用户取消最终动作")

    def _abort_finalization(self, reason: str) -> bool:
        # worker 在停止/异常路径自行关闭端口；未确认关闭的引用必须先收管，
        # 否则协调器会误以为没有未决清理而允许下一次事务。
        adopted = self._host._adopt_worker_unreleased_port()
        if self._host._state is not RunFlowState.FINALIZING:
            if adopted:
                self._require_manual_cleanup(reason)
            self._host._log(f"忽略迟到的连接结束事件: {reason}")
            return False
        if self._host.instrument_worker_running():
            # 线程仍可能正在打开或使用本次连接的端口：此时撤销待提交运行会留下
            # “目录已删、连接仍在进行”的半提交状态。真实线程退出后的收尾会再次
            # 进入本唯一补偿入口。
            self._host._log("连接 worker 仍在运行；暂缓待提交运行补偿")
            return False
        if self._workers.has_unadopted_ports():
            # 业务 error/stopped 可能先于真实线程退出排队；待提交目录必须等端口
            # 收管后再补偿，QThread.finished 会再次进入唯一补偿入口。
            self._host._log("连接 worker 尚未完成端口收管；暂缓待提交运行补偿")
            return False
        if self._ports.current_port is not None:
            self._host.release_instrument_port()
        self._session.connection_cancelling = False
        reconnecting = self._session.finish_reconnect()
        if self._host.has_unreleased_ports():
            self._require_manual_cleanup(reason)
            return False
        compensated = True
        if not reconnecting and self._session.pending_run is not None:
            compensated = self._compensate_pending_run()
        if not compensated:
            self._require_manual_cleanup(reason)
            self._host._log(f"最终动作未完成且需要人工清理: {reason}")
            return False
        if self._session.prepared_run is not None:
            self._publish_state(RunFlowState.RECONNECT_REQUIRED)
        else:
            self._publish_state(RunFlowState.CONFIGURING)
        self._host._log(f"最终动作未提交: {reason}")
        return True

    def _require_manual_cleanup(self, reason: str) -> None:
        """进入人工清理状态：阻断后续事务并把原因交给用户。"""
        self._publish_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self._host._log(f"需要人工清理仪器端口: {reason}")
        self._host._warn(
            "仪器清理未完成",
            "未能确认仪器已安全断开；请在现场确认后重试清理，"
            "清理完成前不能开始测量或重新连接",
        )

    def has_pending_run(self) -> bool:
        """是否存在尚未提交的待提交运行。"""
        return self._session.pending_run is not None

    def abandon_pending_run(self) -> bool:
        """放弃尚未提交的待提交运行（与连接失败补偿共用同一套步骤）。

        只在最终动作之外重试补偿时使用，调用方必须先收尾连接 worker：线程还在
        运行时撤销运行目录会留下“目录已删、连接仍在进行”的半提交状态，因此这里
        直接拒绝。撤销失败保持 ``_pending_run`` 引用并进入人工清理，返回 ``False``；
        成功返回 ``True``。运行已开始或已结束时会由
        :func:`application.run_service.discard_unstarted_run` 拒绝，绝不删除已有的
        测量历史。
        """
        if self._session.pending_run is None:
            return True
        if self._host.has_unreleased_ports():
            return False
        if self._host.instrument_worker_running() or self._host.instrument_worker_owns_port():
            self._host._log("仪器 worker 仍在运行或尚未收管端口；停止并收管后才能撤销待提交运行")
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
        pending = self._session.pending_run
        if pending is None:
            return True
        if pending is self._session.prepared_run:
            self._session.clear_pending(expected=pending)
            self._host._log(
                f"运行 {getattr(pending, 'run_id', pending)} 已是当前运行，"
                "连接未完成时不撤销其目录"
            )
            return True
        if not self._session.pending_run_created_here:
            self._session.clear_pending(expected=pending)
            self._host._log(
                f"运行 {getattr(pending, 'run_id', pending)} 属于已完成的配置保存，"
                "连接未完成时保留其运行目录"
            )
            return True
        try:
            self._discard_pending_run(pending)
        except Exception as failure:  # noqa: BLE001 - 补偿失败必须阻断后续事务
            self._host._log(f"撤销待提交运行失败: {failure}")
            return False
        self._session.clear_pending(expected=pending, clear_background=True)
        self._host._log(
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

__all__ = ["FinalizationHost", "RunFinalizationTransaction"]
