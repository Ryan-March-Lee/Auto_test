"""「未完成测量」QML 会话适配器（S3.3）。

只依赖 ``PySide6.QtCore`` 与纯 Python ``ResumeManagementViewModel``；不导入 QtWidgets、
宿主模块、SQL 或仪器对象。所有槽函数只把用户显式操作转交给 ``ResumeManagementViewModel``
与注入的 S1.4c/S1.4e/S3.2 端口，本身不做任何数据库、锁或仪器调用。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Callable

from PySide6.QtCore import QObject, Property, Signal, Slot

from application.ports.resume_store import ResumeStoreError

from ..resume_view_model import (
    CONFIG_ACTION_NEW_TASK,
    CONFIG_ACTION_NONE,
    CONFIG_ACTION_RESTORE_FROZEN,
    CONTINUE_CONFIG_BUTTON_TEXT,
    NEW_CONFIG_TASK_BUTTON_TEXT,
    UNFINISHED_CATEGORY_LABEL,
    ResumeManagementViewModel,
)

__all__ = ["ResumeSession"]

_CONFIRMATION_FIELDS = (
    "instrument_connection_verified",
    "wiring_confirmed",
    "power_confirmed",
    "configuration_confirmed",
    "calibration_confirmed",
    "communication_recovered",
    "protection_cause_cleared",
    "device_actual_safety_confirmed",
    "dut_confirmed",
    "original_data_applicable",
    "path2_confirmed",
)


def _binding_error_for(mode: Any, discovery: Any, management: Any, safety_gate: Any) -> str:
    """返回显式模式绑定的非空拒绝原因；全部端口与模式合法时返回空串。"""
    if mode not in ("formal", "mock"):
        return "无法确认当前工作模式（正式/Mock），已拒绝未完成测量操作"
    label = "Mock" if mode == "mock" else "正式"
    if (
        discovery is None
        or not callable(getattr(discovery, "list_incomplete_tasks", None))
        or not callable(getattr(discovery, "load_task", None))
    ):
        return f"{label}续测发现服务缺失，已拒绝未完成测量操作"
    if management is None or not all(
        callable(getattr(management, name, None))
        for name in ("rename_task", "delete_task", "restart_task")
    ):
        return f"{label}续测管理服务缺失，已拒绝未完成测量操作"
    if safety_gate is None or not (
        callable(getattr(safety_gate, "explicit_continue", None))
        or callable(getattr(safety_gate, "continue_explicitly", None))
        or callable(safety_gate)
    ):
        return f"{label}续测继续安全门服务缺失，已拒绝未完成测量操作"
    return ""


class _EmptyResumeDiscovery:
    """未注入 S1.4c 发现端口时的只读空替身（零文件、零锁、零仪器）。"""

    def list_incomplete_tasks(self) -> tuple[Any, ...]:
        return ()

    def load_task(self, stage_task_id: str) -> Any:
        raise ResumeStoreError(
            f"未注入 ResumeDiscoveryPort，无法读取 {stage_task_id}",
            reason_code="discovery_port_unavailable",
        )


class ResumeSession(QObject):
    """QML 面向「未完成测量」管理页/启动提示的窄适配器。"""

    changed = Signal()
    taskLoaded = Signal("QVariantMap")
    continueFinished = Signal("QVariantMap")
    renameFinished = Signal(bool, str)
    deleteFinished = Signal(bool, str)
    restartFinished = Signal(str)
    confirmationsReset = Signal()

    def __init__(
        self,
        discovery: Any = None,
        management: Any = None,
        safety_gate: Any = None,
        parent: QObject | None = None,
        *,
        view_model: ResumeManagementViewModel | None = None,
        current_config_provider: Callable[[], Any] | None = None,
        restart_run_id_factory: Callable[[], str] | None = None,
        log: Callable[[str], Any] | None = None,
        startup_check: bool = True,
        mode: str | None = None,
        explicit_binding: bool = False,
        binding_error: str = "",
        mode_provider: Callable[[], str | None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._log = log
        self._load_generation = 0
        self._confirmations = {
            field: False for field in _CONFIRMATION_FIELDS
        }
        # 确认作用域：每项确认记录写入时的 (scope_token, field)；仅当 scope_token
        # 与当前加载代次+任务身份完全一致时才可读；任何加载代次/投影变化后旧值
        # 一律视为不可见（读取返回 False），绝不依赖 QML 侧异步复位。
        self._confirmation_scope_token = ""
        # 已作废作用域：loadTask 等操作后需经作用域 API 重新写入才可用。
        self._confirmation_scope_cleared = False
        self._mode = ""
        self._binding_ready = True
        self._binding_error = ""
        self._mode_provider = mode_provider
        if view_model is not None:
            self._vm = view_model
            return
        if explicit_binding:
            normalized = mode if mode in ("formal", "mock") else ""
            error = binding_error or _binding_error_for(
                normalized, discovery, management, safety_gate
            )
            if not error:
                self._vm = ResumeManagementViewModel(
                    discovery,
                    management=management,
                    safety_gate=safety_gate,
                    current_config_provider=current_config_provider,
                    restart_run_id_factory=restart_run_id_factory,
                    startup_check=startup_check,
                    log=log,
                )
                self._mode = normalized
                self._vm._mode = normalized
                return
            self._vm = ResumeManagementViewModel(
                _EmptyResumeDiscovery(),
                management=None,
                safety_gate=None,
                current_config_provider=current_config_provider,
                restart_run_id_factory=restart_run_id_factory,
                startup_check=False,
                log=log,
            )
            self._mode = normalized
            self._binding_ready = False
            self._binding_error = error
            self._vm._mode = normalized
            self._vm.reset_for_mode_switch(error_message=error)
            return
        self._vm = ResumeManagementViewModel(
            discovery if discovery is not None else _EmptyResumeDiscovery(),
            management=management,
            safety_gate=safety_gate,
            current_config_provider=current_config_provider,
            restart_run_id_factory=restart_run_id_factory,
            startup_check=startup_check,
            log=log,
        )

    @property
    def view_model(self) -> ResumeManagementViewModel:
        """供测试/组合根只读检视 ViewModel 状态（窄构造器的后端绑定）。"""
        return self._vm

    @property
    def mode(self) -> str:
        """当前显式绑定的工作模式（``formal``/``mock``，未知或未绑定为空串）。"""
        return self._mode

    @property
    def bindingError(self) -> str:
        return self._binding_error

    def _current_binding_error(self) -> str:
        if not self._binding_ready:
            return self._binding_error or "续测服务模式绑定失败，已拒绝未完成测量操作"
        if self._mode_provider is not None:
            try:
                expected = self._mode_provider()
            except (AttributeError, TypeError, ValueError, RuntimeError):
                expected = None
            if expected not in ("formal", "mock"):
                return "无法确认当前工作模式（正式/Mock），已拒绝未完成测量操作"
            if expected != self._mode:
                return (
                    f"当前工作模式已切换为 {expected}，续测服务尚未绑定，"
                    "已拒绝未完成测量操作"
                )
        return ""

    def _refuse_if_unbound(self, stage_task_id: str = "") -> bool:
        """绑定无效或模式已漂移时记录本地拒绝并返回 True；不调用任何端口。"""
        message = self._current_binding_error()
        if not message:
            return False
        self._vm.record_local_refusal(message, stage_task_id or None)
        return True

    def bind_mode(
        self,
        mode: str | None,
        *,
        discovery: Any = None,
        management: Any = None,
        safety_gate: Any = None,
        binding_error: str = "",
    ) -> bool:
        """按显式工作模式重绑续测端口；切换或失败时清除跨模式状态与确认。"""
        normalized = mode if mode in ("formal", "mock") else ""
        error = binding_error or _binding_error_for(
            normalized, discovery, management, safety_gate
        )
        if error:
            self._mode = normalized
            self._binding_ready = False
            self._binding_error = error
            self._vm.bind_service_ports(
                discovery=_EmptyResumeDiscovery(),
                management=None,
                safety_gate=None,
                mode=normalized,
            )
            self._vm.reset_for_mode_switch(error_message=error)
            self._load_generation += 1
            self._invalidate_confirmations()
            self.confirmationsReset.emit()
            self.changed.emit()
            return False
        mode_changed = (not self._binding_ready) or (self._mode != normalized)
        self._mode = normalized
        self._binding_ready = True
        self._binding_error = ""
        self._vm.bind_service_ports(
            discovery=discovery,
            management=management,
            safety_gate=safety_gate,
            mode=normalized,
        )
        if mode_changed:
            self._vm.reset_for_mode_switch()
            self._load_generation += 1
            self._invalidate_confirmations()
            self.confirmationsReset.emit()
        self.changed.emit()
        return True

    def attach_ports(
        self,
        *,
        discovery: Any = None,
        management: Any = None,
        safety_gate: Any = None,
        current_config_provider: Callable[[], Any] | None = None,
        restart_run_id_factory: Callable[[], str] | None = None,
    ) -> None:
        """注入组合根端口（仅端口引用，不触发读取/加载/仪器）。"""
        if discovery is not None:
            self._vm._discovery = discovery
        if management is not None:
            self._vm._management = management
        if safety_gate is not None:
            self._vm._safety_gate = safety_gate
        if current_config_provider is not None:
            self._vm._current_config_provider = current_config_provider
        if restart_run_id_factory is not None:
            self._vm._restart_run_id_factory = restart_run_id_factory
        self.changed.emit()

    # ---- 只读属性 ----------------------------------------------------------

    categoryLabel = Property(
        str, lambda self: UNFINISHED_CATEGORY_LABEL, constant=True
    )
    items = Property(
        "QVariantList", lambda self: self._vm.items_as_maps(), notify=changed
    )
    tasks = Property(
        "QVariantList", lambda self: self._vm.items_as_maps(), notify=changed
    )
    taskCount = Property(
        int, lambda self: len(self._vm.items), notify=changed
    )
    selectedStageTaskId = Property(
        str,
        lambda self: self._vm.selected_stage_task_id or "",
        notify=changed,
    )
    selectedItem = Property(
        "QVariantMap",
        lambda self: self._vm.selected_item.to_map() if self._vm.selected_item else {},
        notify=changed,
    )
    detail = Property(
        "QVariantMap", lambda self: self._vm.detail_map, notify=changed
    )
    detailMap = Property(
        "QVariantMap", lambda self: self._vm.detail_map, notify=changed
    )
    hasLoadedTask = Property(
        bool, lambda self: self._vm.has_loaded_task, notify=changed
    )
    loadedStageTaskId = Property(
        str,
        lambda self: self._vm.projection.stage_task_id if self._vm.projection else "",
        notify=changed,
    )
    loadGeneration = Property(int, lambda self: self._load_generation, notify=changed)
    statusMessage = Property(
        str, lambda self: self._vm.status_message, notify=changed
    )
    lastError = Property(str, lambda self: self._vm.last_error, notify=changed)
    startupPrompt = Property(
        str, lambda self: self._vm.startup_prompt, notify=changed
    )
    startupPromptVisible = Property(
        bool, lambda self: self._vm.has_startup_prompt, notify=changed
    )
    startupTaskCount = Property(
        int, lambda self: self._vm.startup_task_count, notify=changed
    )
    confirmDeleteOpen = Property(
        bool, lambda self: self._vm.delete_confirmation_pending, notify=changed
    )
    confirmDeleteText = Property(
        str, lambda self: self._vm.confirm_delete_text, notify=changed
    )
    pendingDeleteStageTaskId = Property(
        str,
        lambda self: self._vm.pending_delete_stage_task_id or "",
        notify=changed,
    )
    canDeleteSelected = Property(
        bool, lambda self: self._vm.can_delete_selected, notify=changed
    )
    canRenameSelected = Property(
        bool, lambda self: self._vm.can_rename_selected, notify=changed
    )
    canRestart = Property(
        bool, lambda self: self._vm.has_loaded_task, notify=changed
    )
    startButtonText = Property(
        str, lambda self: self._vm.start_button_text, notify=changed
    )
    restartButtonText = Property(
        str, lambda self: self._vm.restart_button_text, notify=changed
    )
    restoreConfigText = Property(
        str, lambda self: CONTINUE_CONFIG_BUTTON_TEXT, constant=True
    )
    newConfigTaskText = Property(
        str, lambda self: NEW_CONFIG_TASK_BUTTON_TEXT, constant=True
    )
    configAction = Property(
        str, lambda self: self._vm.config_action or CONFIG_ACTION_NONE, notify=changed
    )
    confirmationMap = Property(
        "QVariantMap", lambda self: dict(self._confirmations_effective()), notify=changed
    )
    confirmationScopeToken = Property(
        str, lambda self: self._confirmation_state_key, notify=changed
    )

    # ---- 确认作用域：全部读写都必须绑定当前加载代次 + 任务身份 ----------------

    def _confirmation_scope_signature(self) -> tuple[str, int, str, str, str, str]:
        projection = self._vm.projection
        sid = projection.stage_task_id if projection is not None else ""
        stage = projection.stage if projection is not None else ""
        run_id = getattr(projection, "run_id", "") if projection is not None else ""
        return (
            self._mode,
            int(self._load_generation),
            str(self._vm.mode or ""),
            str(sid),
            str(run_id or ""),
            str(stage),
        )

    @property
    def _confirmation_state_key(self) -> str:
        mode, generation, vm_mode, sid, run_id, stage = self._confirmation_scope_signature()
        return (
            f"{mode}:{vm_mode}:{generation}:{sid}:{run_id}:{stage}"
        )

    def _confirmation_token_matches(self, scope_token: str | None = None) -> bool:
        """校验调用方携带的 scope token 是否等于当前加载代次 + 任务身份。"""
        if self._current_binding_error():
            return False
        current = self._confirmation_state_key
        projection = self._vm.projection
        if projection is None:
            return False
        token = current if scope_token is None else str(scope_token or "")
        return bool(token) and token == current

    def _confirmations_effective(self) -> dict[str, bool]:
        if not self._confirmation_token_matches():
            self._clear_confirmations()
            return {field: False for field in _CONFIRMATION_FIELDS}
        if self._confirmation_scope_cleared:
            return {field: False for field in _CONFIRMATION_FIELDS}
        if self._confirmation_scope_token != self._confirmation_state_key:
            return {field: False for field in _CONFIRMATION_FIELDS}
        return dict(self._confirmations)

    def normalized_confirmation_snapshot(self, values: Any) -> dict[str, bool]:
        """把调用方确认映射规范化为固定字段布尔快照。"""
        source = values if isinstance(values, Mapping) else {}
        return {field: bool(source.get(field, False)) for field in _CONFIRMATION_FIELDS}

    def scoped_confirmation_snapshot(self) -> tuple[str, dict[str, bool]]:
        """原子读取当前作用域 token 与生效确认快照（同一状态判定，无竞态窗口）。"""
        if not self._confirmation_token_matches():
            self._clear_confirmations()
            return "", {field: False for field in _CONFIRMATION_FIELDS}
        token = self._confirmation_state_key
        if self._confirmation_scope_cleared or self._confirmation_scope_token != token:
            return token, {field: False for field in _CONFIRMATION_FIELDS}
        return token, dict(self._confirmations)

    def _clear_confirmations(self) -> None:
        for field in self._confirmations:
            self._confirmations[field] = False
        self._confirmation_scope_token = ""

    def _invalidate_confirmations(self) -> None:
        """作废当前作用域的全部确认：清空值并标记必须经作用域 API 重新写入。"""
        self._clear_confirmations()
        self._confirmation_scope_cleared = True

    def _reset_confirmations(self) -> None:
        """清除路径先作废再广播复位（幂等，可连续调用）。"""
        self._invalidate_confirmations()
        self.confirmationsReset.emit()

    @Slot()
    def clear_confirmations(self) -> None:
        """清空全部确认并通知界面复位。"""
        self._invalidate_confirmations()
        self.confirmationsReset.emit()

    verification = Signal(str)

    @Slot(str, result=bool)
    def confirmationValue(self, field: str) -> bool:
        return bool(self._confirmations_effective().get(str(field), False))

    @Slot(str, bool, result=bool)
    def setConfirmation(self, field: str, value: bool) -> bool:
        """兼容旧调用：写入并绑定「此刻」的当前 loadedStageTaskId + loadGeneration。

        未加载任务、绑定无效或确认已被 load/restart/reset/consume/clear/mode rebind
        等生命周期作废后一律拒绝；作废后必须经作用域 API（QML 复选框）重新写入。
        """
        key = str(field or "")
        if key not in self._confirmations:
            return False
        return self._apply_scoped_confirmation("", key, value)

    @Slot(str, str, bool, result=bool)
    def setScopedConfirmation(
        self, scope_token: str, field: str, value: bool
    ) -> bool:
        """QML 复选框作用域写入：scope token 必须等于当前加载代次+任务身份。

        旧任务/旧代次的迟到勾选被拒绝并清空当前确认，绝不落入新作用域。
        """
        key = str(field or "")
        if key not in self._confirmations:
            return False
        token = str(scope_token or "")
        if not token or not self._confirmation_token_matches(token):
            self._invalidate_confirmations()
            return False
        return self._apply_scoped_confirmation(token, key, value)

    def _apply_scoped_confirmation(self, token: str, key: str, value: bool) -> bool:
        if not self._confirmation_token_matches():
            self._clear_confirmations()
            return False
        current = self._confirmation_state_key
        if token and token != current:
            # 旧任务/旧代次的迟到写入：拒绝并作废当前确认。
            self._invalidate_confirmations()
            return False
        if not token and self._confirmation_scope_cleared:
            # 作废后无 token 兼容槽永远拒绝，且不重新建立作用域。
            self._clear_confirmations()
            return False
        if self._confirmation_scope_token != current:
            # 作用域首次写入：以当前作用域为基准，旧作用域的值已不可见。
            self._clear_confirmations()
            self._confirmation_scope_token = current
        if token:
            # 作用域 API 写入显式恢复被 load/restart/reset/consume 作废的作用域。
            self._confirmation_scope_cleared = False
        self._confirmations[key] = bool(value)
        self.verification.emit(key)
        return True

    @Slot(str, list)
    def confirmationMatches(self, key: str, current: list) -> bool:
        """旧协议兼容：比对整段确认状态键是否等于当前 (代次:任务) 键。"""
        del current
        return str(key or "") == self._legacy_state_key

    @property
    def _legacy_state_key(self) -> str:
        projection = self._vm.projection
        return f"{self._load_generation}:{projection.stage_task_id if projection else ''}"

    # ---- 只读操作槽函数 ----------------------------------------------------

    @Slot()
    def refresh(self) -> None:
        if self._refuse_if_unbound():
            self.changed.emit()
            return
        self._vm.refresh()
        self.changed.emit()

    @Slot(str)
    def selectTask(self, stage_task_id: str) -> None:
        if self._refuse_if_unbound(stage_task_id):
            self.changed.emit()
            return
        self._vm.select_task(stage_task_id)
        # 选择≠加载时也清空确认：旧任务勾选绝不被新选择/新加载任务继承。
        self._invalidate_confirmations()
        self.changed.emit()

    @Slot(str)
    def loadTask(self, stage_task_id: str) -> None:
        if self._refuse_if_unbound(stage_task_id):
            self._invalidate_confirmations()
            self.confirmationsReset.emit()
            self.changed.emit()
            return
        projection = self._vm.load_task(stage_task_id)
        self._load_generation += 1
        # 先显式复位确认再广播加载完成，杜绝同步信号监听者读到旧勾选。
        self._invalidate_confirmations()
        self.confirmationsReset.emit()
        self.changed.emit()
        if projection is not None:
            self.taskLoaded.emit(projection.to_detail_map())

    @Slot()
    def refreshTaskPreservingStatus(self, stage_task_id: str) -> Any:
        """刷新当前已加载任务投影但保留现有状态/错误消息（终态结算后使用）。"""
        sid = str(stage_task_id or "").strip()
        if not sid:
            return None
        if self._refuse_if_unbound(sid):
            self.changed.emit()
            return None
        projection = self._vm.refresh_projection_preserving_status(sid)
        if projection is None:
            return None
        self._load_generation += 1
        self._invalidate_confirmations()
        self.confirmationsReset.emit()
        self.changed.emit()
        self.taskLoaded.emit(projection.to_detail_map())
        return projection

    @Slot()
    def loadSelected(self) -> None:
        self.loadTask(self._vm.selected_stage_task_id or "")

    @Slot()
    def dismissStartupPrompt(self) -> None:
        if self._refuse_if_unbound():
            self.changed.emit()
            return
        self._vm.dismiss_startup_prompt()
        self.changed.emit()

    @Slot()
    def viewStartupArchive(self) -> None:
        if self._refuse_if_unbound():
            self.changed.emit()
            return
        self._vm.open_startup_prompt()
        self.changed.emit()

    # ---- 命名槽函数（只经 ResumeManagementPort.rename_task） ---------------

    @Slot(str, str)
    def renameTask(self, stage_task_id: str, new_name: str) -> None:
        if self._refuse_if_unbound(stage_task_id):
            message = self._vm.last_error
            self.changed.emit()
            self.renameFinished.emit(False, message)
            return
        ok, message = self._vm.rename_task(stage_task_id, new_name)
        self.changed.emit()
        self.renameFinished.emit(ok, message)

    @Slot(str)
    def renameSelected(self, new_name: str) -> None:
        self.renameTask(self._vm.selected_stage_task_id or "", new_name)

    # ---- 删除槽函数（确认框 → 取消零调用 / 确认仅 delete_task） ------------

    @Slot(str)
    def requestDelete(self, stage_task_id: str) -> None:
        target = stage_task_id or self._vm.selected_stage_task_id
        if self._refuse_if_unbound(target or ""):
            self.changed.emit()
            return
        self._vm.request_delete(target)
        self.changed.emit()

    @Slot()
    def requestDeleteSelected(self) -> None:
        self.requestDelete(self._vm.selected_stage_task_id or "")

    @Slot()
    def cancelDelete(self) -> None:
        if self._refuse_if_unbound():
            self.changed.emit()
            return
        self._vm.cancel_delete()
        self.changed.emit()

    @Slot()
    def confirmDelete(self) -> None:
        target = (
            self._vm.pending_delete_stage_task_id
            or self._vm.selected_stage_task_id
            or ""
        )
        if self._refuse_if_unbound(target):
            message = self._vm.last_error
            self.changed.emit()
            self.deleteFinished.emit(False, message)
            return
        ok, message = self._vm.confirm_delete(target or None)
        self.changed.emit()
        self.deleteFinished.emit(ok, message)

    # ---- 重新开始与配置变化分支 --------------------------------------------

    @Slot()
    def restartSelected(self) -> None:
        self.restartTask("")

    @Slot(str)
    def restartTask(self, original_stage_task_id: str) -> None:
        if self._refuse_if_unbound(original_stage_task_id):
            self._invalidate_confirmations()
            self.confirmationsReset.emit()
            self.changed.emit()
            self.restartFinished.emit("")
            return
        self._invalidate_confirmations()
        self.confirmationsReset.emit()
        detail = self._vm.restart_task(original_stage_task_id or None)
        if detail is not None:
            self._load_generation += 1
        # restart 后（无论成功与否）确认均不再可信：成功切到新任务/新代次，失败也保守作废。
        self._invalidate_confirmations()
        self.confirmationsReset.emit()
        self.changed.emit()
        new_sid = detail.summary.stage_task_id if detail is not None else ""
        self.restartFinished.emit(new_sid)
        if detail is not None:
            self.taskLoaded.emit(self._vm.detail_map)

    @Slot()
    def chooseRestoreFrozen(self) -> None:
        if self._refuse_if_unbound():
            self.changed.emit()
            return
        self._vm.choose_restore_frozen_config()
        self.changed.emit()

    @Slot()
    def chooseNewConfig(self) -> None:
        if self._refuse_if_unbound():
            self.changed.emit()
            return
        self._vm.choose_new_config_task()
        self.changed.emit()

    # ---- 继续测量（唯一由主按钮经测量页提交的续测入口） ---------------------

    def continueFromMeasurementPage(
        self,
        target_stage_task_id: str,
        confirmations: dict | None = None,
        config_action: str | None = None,
        origin_key: str = "",
        scope_token: str = "",
    ) -> Any:
        """供测量阶段页横幅调用的显式续测入口：绑定本页展示的任务标识并分发结果事件。

        只有 ``target_stage_task_id`` 与共享 VM 当前加载投影一致时才进入安全门；
        ``scope_token`` 为任务勾选时采集的作用域 token（加载代次 + 任务身份），与此刻
        作用域不一致时确认一律按全 False 进门；无论来自哪个页面，结果均经
        ``continueFinished`` 携带 ``stageTaskId`` 与 ``originKey`` 分发一次。
        """
        return self._run_continue(
            confirmations or {},
            config_action=config_action,
            origin_key=origin_key or "measurement_page",
            expected_stage_task_id=target_stage_task_id or None,
            scope_token=scope_token or "",
        )

    def _emit_prepare_refusal(
        self,
        message: str,
        target_sid: str,
        origin_key: str,
        *,
        invalidate: bool,
    ) -> None:
        if invalidate:
            self._invalidate_confirmations()
            self.confirmationsReset.emit()
        out_map = {
            "handled": False,
            "passed": False,
            "action": "blocked",
            "stageTaskId": target_sid,
            "newStageTaskId": "",
            "safetyCheckId": "",
            "measurementStarted": False,
            "error": message,
            "blockingReasons": [message],
            "originKey": origin_key,
            "asyncWorker": True,
        }
        self.changed.emit()
        self.continueFinished.emit(out_map)

    def _prepare_continue_request(
        self,
        confirmations: dict,
        *,
        config_action: str | None,
        origin_key: str,
        expected_stage_task_id: str | None = None,
        scope_token: str | None = None,
    ) -> dict[str, Any] | None:
        """按作用域/目标身份校验并构造显式继续请求（同步与异步入口共用）。"""
        current_proj = self._vm.projection
        target_sid = str(
            expected_stage_task_id
            or (current_proj.stage_task_id if current_proj is not None else "")
            or ""
        )
        # 调用安全门前冻结本次确认快照（布尔值拷贝），同步信号期间任何勾选复位都不影响本次快照。
        snapshot = {
            str(k): v for k, v in dict(confirmations or {}).items()
            if k not in ("stage_task_id", "explicit_user_continue")
        }

        if self._refuse_if_unbound(target_sid):
            message = self._vm.last_error
            self._invalidate_confirmations()
            self.confirmationsReset.emit()
            self.changed.emit()
            self.continueFinished.emit({
                "handled": False,
                "passed": False,
                "action": "blocked",
                "stageTaskId": target_sid,
                "newStageTaskId": "",
                "safetyCheckId": "",
                "measurementStarted": False,
                "error": message,
                "blockingReasons": [message],
                "originKey": origin_key,
                "asyncWorker": True,
            })
            return None

        if current_proj is None or current_proj.stage_task_id != target_sid:
            message = (
                f"续测目标与共享投影不一致（目标 {target_sid or '无'}，共享投影 "
                f"{current_proj.stage_task_id if current_proj is not None else '无'}），"
                "已拒绝进入安全门，请重新加载目标任务"
            )
            self._vm.record_local_refusal(message, target_sid)
            self._invalidate_confirmations()
            self.confirmationsReset.emit()
            self.changed.emit()
            self.continueFinished.emit({
                "handled": False,
                "passed": False,
                "action": "blocked",
                "stageTaskId": target_sid,
                "newStageTaskId": "",
                "safetyCheckId": "",
                "measurementStarted": False,
                "error": message,
                "blockingReasons": [message],
                "originKey": origin_key,
                "asyncWorker": True,
            })
            return None

        # 确认必须绑定「此刻」的加载代次 + 任务身份：调用方携带的 scope token
        # 若与当前作用域不一致（旧任务/旧代次的复选框或快照），每个确认字段一律按
        # False 处理，绝不进门携带旧值；只有经作用域 API 写入当前任务的确认才生效。
        # 同时不信任调用方传入的快照：与当前作用域生效快照不一致时同样失败关闭为全 False。
        current_token, scoped_map = self.scoped_confirmation_snapshot()
        scope_ok = (
            bool(scope_token)
            and self._confirmation_token_matches(scope_token)
            and not self._confirmation_scope_cleared
            and self._confirmation_scope_token == self._confirmation_state_key
            and current_token == self._confirmation_state_key
        )
        supplied = self.normalized_confirmation_snapshot(confirmations)
        if not scope_ok or supplied != scoped_map:
            snapshot = {field: False for field in _CONFIRMATION_FIELDS}
        else:
            snapshot = dict(scoped_map)

        # 若列表选中项与已加载投影不一致（选择≠加载），拒绝携带任何确认进门，提示先加载。
        selected_sid = str(self._vm.selected_stage_task_id or "")
        if selected_sid and selected_sid != target_sid:
            message = (
                f"当前列表选中任务 {selected_sid} 与已加载任务 {target_sid} 不一致（尚未加载选中项），"
                "已拒绝继续测量；请先加载目标任务再确认"
            )
            self._vm.record_local_refusal(message, target_sid)
            self._invalidate_confirmations()
            self.confirmationsReset.emit()
            self.changed.emit()
            self.continueFinished.emit({
                "handled": False,
                "passed": False,
                "action": "blocked",
                "stageTaskId": target_sid,
                "newStageTaskId": "",
                "safetyCheckId": "",
                "measurementStarted": False,
                "error": message,
                "blockingReasons": [message],
                "originKey": origin_key,
                "asyncWorker": True,
            })
            return None

        prepared = self._vm.prepare_continue_execution(
            confirmations=snapshot,
            config_action=config_action,
            stage_task_id=target_sid,
        )
        if prepared is None:
            message = self._vm.last_error or self._vm.status_message or "安全门拒绝继续测量"
            self._emit_prepare_refusal(
                message, target_sid, origin_key, invalidate=False
            )
            return None
        result = dict(prepared)
        result["origin_key"] = origin_key
        result["target_sid"] = target_sid
        result["snapshot"] = snapshot
        return result

    def prepareContinueFromMeasurementPage(
        self,
        target_stage_task_id: str,
        confirmations: dict | None = None,
        config_action: str | None = None,
        origin_key: str = "",
        scope_token: str = "",
    ) -> dict[str, Any] | None:
        """原页异步续测入口的准备阶段：只校验/构造请求，不进入安全门或仪器。"""
        return self._prepare_continue_request(
            confirmations or {},
            config_action=config_action,
            origin_key=origin_key or "measurement_page",
            expected_stage_task_id=target_stage_task_id or None,
            scope_token=scope_token or "",
        )

    def applyContinueWorkerPayload(
        self, prepared: Mapping[str, Any], payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        """应用异步续测 worker 完成载荷，保持确认消费/VM 状态与同步入口一致语义。"""
        target_sid = str(prepared.get("target_sid") or "")
        origin_key = str(prepared.get("origin_key") or "")
        outcome = payload.get("outcome")
        kind = str(payload.get("kind") or "")
        error_text = str(payload.get("error") or payload.get("reason") or "")
        sid = str(payload.get("stageTaskId") or outcome and getattr(outcome, "stage_task_id", "") or target_sid)
        if outcome is not None:
            self._vm.apply_continue_outcome(outcome, stage_task_id=sid)
            consumed = bool(
                getattr(outcome, "measurement_started", False)
                or getattr(outcome, "new_stage_task_id", None)
                or getattr(getattr(outcome, "report", None), "passed", False)
            )
            out_map = self._outcome_map(outcome, target_sid=target_sid, origin_key=origin_key)
        else:
            if kind in ("failed", "stopped"):
                self._vm.record_continue_failure(
                    error_text or ("续测失败" if kind == "failed" else "用户停止"),
                    stage_task_id=sid,
                    prefix="续测已中断（已保留存档）",
                )
            else:
                req = prepared.get("request")
                self._vm.record_continue_failure(
                    error_text or "续测安全门拒绝继续测量",
                    stage_task_id=sid,
                    prefix="安全门拒绝继续测量（已保留存档，未开测）",
                    reason_code=str(payload.get("reasonCode") or ""),
                    blocking_reasons=tuple(payload.get("blockingReasons") or ()),
                )
            message = self._vm.last_error or error_text or "安全门拒绝继续测量"
            consumed = False
            out_map = {
                "handled": False,
                "passed": False,
                "action": "blocked",
                "stageTaskId": sid or target_sid,
                "newStageTaskId": "",
                "safetyCheckId": "",
                "measurementStarted": False,
                "error": message,
                "blockingReasons": [message],
                "originKey": origin_key,
            }
        out_map = dict(out_map)
        out_map["asyncWorker"] = True
        out_map["kind"] = kind
        out_map["measurementCompleted"] = bool(
            getattr(outcome, "measurement_completed", False)
        ) if outcome is not None else False
        if consumed:
            self._invalidate_confirmations()
            self.confirmationsReset.emit()
        self.changed.emit()
        self.continueFinished.emit(out_map)
        return out_map

    def _run_continue(
        self,
        confirmations: dict,
        *,
        config_action: str | None,
        origin_key: str,
        expected_stage_task_id: str | None = None,
        scope_token: str | None = None,
    ) -> Any:
        prepared = self._prepare_continue_request(
            confirmations,
            config_action=config_action,
            origin_key=origin_key,
            expected_stage_task_id=expected_stage_task_id,
            scope_token=scope_token,
        )
        if prepared is None:
            return None
        target_sid = str(prepared.get("target_sid") or "")
        outcome = self._vm.execute_prepared_continue(prepared)
        consumed = bool(
            outcome is not None
            and (
                getattr(outcome, "measurement_started", False)
                or getattr(outcome, "new_stage_task_id", None)
                or getattr(getattr(outcome, "report", None), "passed", False)
            )
        )
        # 在任何信号 emit 之前立即冻结本次结果与拒因快照，避免同步监听者改动共享消息后串改本次事件。
        out_map = self._outcome_map(outcome, target_sid=target_sid, origin_key=origin_key)
        if consumed:
            self._invalidate_confirmations()
            self.confirmationsReset.emit()
        self.changed.emit()
        self.continueFinished.emit(out_map)
        return outcome

    def reset_loaded(self) -> None:
        """窗口运行复位时清除本地加载投影（不触碰端口存储）。"""
        self._vm.clear_loaded_task()
        self._load_generation += 1
        self._invalidate_confirmations()
        self.confirmationsReset.emit()
        self.changed.emit()

    def _outcome_map(
        self,
        outcome: Any,
        *,
        target_sid: str | None = None,
        origin_key: str = "",
    ) -> dict[str, Any]:
        fallback_sid = str(
            target_sid
            if target_sid is not None
            else (self._vm.projection.stage_task_id if self._vm.projection else "")
        )
        if outcome is None:
            message = self._vm.last_error or self._vm.status_message or "安全门拒绝继续测量"
            return {
                "handled": False,
                "passed": False,
                "action": "blocked",
                "stageTaskId": fallback_sid,
                "newStageTaskId": "",
                "safetyCheckId": "",
                "measurementStarted": False,
                "error": message,
                "blockingReasons": [message],
                "originKey": origin_key,
            }
        report = getattr(outcome, "report", None)
        passed = getattr(report, "passed", None)
        if passed is None:
            passed = getattr(outcome, "passed", False)
        new_sid = getattr(outcome, "new_stage_task_id", None)
        action = str(getattr(outcome, "action", "continue"))
        blocking_reasons = [str(r) for r in (getattr(report, "blocking_reasons", ()) or ())]
        error_text = "" if (passed or new_sid) else (self._vm.last_error or "、".join(blocking_reasons))
        return {
            "handled": True,
            "passed": True if (new_sid and action == "new_task") else (bool(passed) if passed is not None else False),
            "action": action,
            "stageTaskId": str(getattr(outcome, "stage_task_id", "") or fallback_sid),
            "newStageTaskId": str(new_sid) if new_sid else "",
            "safetyCheckId": str(getattr(outcome, "safety_check_id", "") or ""),
            "measurementStarted": bool(getattr(outcome, "measurement_started", False)),
            "error": error_text,
            "blockingReasons": blocking_reasons,
            "originKey": origin_key,
        }
