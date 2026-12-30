"""「未完成测量」QML 会话适配器（S3.3）。

只依赖 ``PySide6.QtCore`` 与纯 Python ``ResumeManagementViewModel``；不导入 QtWidgets、
宿主模块、SQL 或仪器对象。所有槽函数只把用户显式操作转交给 ``ResumeManagementViewModel``
与注入的 S1.4c/S1.4e/S3.2 端口，本身不做任何数据库、锁或仪器调用。
"""

from __future__ import annotations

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
        self.changed.emit()

    @Slot(str)
    def loadTask(self, stage_task_id: str) -> None:
        if self._refuse_if_unbound(stage_task_id):
            self.confirmationsReset.emit()
            self.changed.emit()
            return
        projection = self._vm.load_task(stage_task_id)
        self._load_generation += 1
        # 先显式复位确认再广播加载完成，杜绝同步信号监听者读到旧勾选。
        self.confirmationsReset.emit()
        self.changed.emit()
        if projection is not None:
            self.taskLoaded.emit(projection.to_detail_map())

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
            self.confirmationsReset.emit()
            self.changed.emit()
            self.restartFinished.emit("")
            return
        self.confirmationsReset.emit()
        detail = self._vm.restart_task(original_stage_task_id or None)
        if detail is not None:
            self._load_generation += 1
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

    @Slot()
    @Slot("QVariantMap")
    def restoreOriginalConfigAndContinue(self, confirmations: dict | None = None) -> None:
        self._run_continue(
            confirmations or {},
            config_action=CONFIG_ACTION_RESTORE_FROZEN,
            origin_key="unfinished_panel",
            use_restored_entry=True,
        )

    @Slot()
    @Slot("QVariantMap")
    def continueWithNewConfigTask(self, confirmations: dict | None = None) -> None:
        if not self._current_binding_error():
            self._vm.set_config_action(CONFIG_ACTION_NEW_TASK)
        self._run_continue(
            confirmations or {},
            config_action=CONFIG_ACTION_NEW_TASK,
            origin_key="unfinished_panel",
        )

    # ---- 继续测量（唯一进入 S3.2 安全门流程的槽） ---------------------------

    @Slot()
    def continueMeasurement(self) -> None:
        self.continueMeasurementWithConfirmations({})

    @Slot("QVariantMap")
    def continueMeasurementWithConfirmations(self, confirmations: dict) -> None:
        self._run_continue(
            confirmations or {},
            config_action=None,
            origin_key="unfinished_panel",
        )

    @Slot("QVariantMap")
    def continueWithConfigAction(self, payload: dict) -> None:
        payload = dict(payload or {})
        action = payload.pop("configAction", None) or self._vm.config_action
        if action in (None, CONFIG_ACTION_NONE, ""):
            action = None
        self._run_continue(payload, config_action=action, origin_key="unfinished_panel")

    def continueFromMeasurementPage(
        self,
        target_stage_task_id: str,
        confirmations: dict | None = None,
        config_action: str | None = None,
        origin_key: str = "",
    ) -> Any:
        """供测量阶段页横幅调用的显式续测入口：绑定本页展示的任务标识并分发结果事件。

        只有 ``target_stage_task_id`` 与共享 VM 当前加载投影一致时才进入安全门；
        无论来自哪个页面，结果均经 ``continueFinished`` 携带 ``stageTaskId`` 与 ``originKey``
        分发一次，供各页面按任务/来源归属处理。
        """
        return self._run_continue(
            confirmations or {},
            config_action=config_action,
            origin_key=origin_key or "measurement_page",
            expected_stage_task_id=target_stage_task_id or None,
        )

    def _run_continue(
        self,
        confirmations: dict,
        *,
        config_action: str | None,
        origin_key: str,
        expected_stage_task_id: str | None = None,
        use_restored_entry: bool = False,
    ) -> Any:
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

        def _emit_local_refusal(message: str) -> None:
            self._vm.record_local_refusal(message, target_sid)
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
            }
            self.confirmationsReset.emit()
            self.changed.emit()
            self.continueFinished.emit(out_map)

        if self._refuse_if_unbound(target_sid):
            message = self._vm.last_error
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
            })
            return None

        if current_proj is None or current_proj.stage_task_id != target_sid:
            _emit_local_refusal(
                f"续测目标与共享投影不一致（目标 {target_sid or '无'}，共享投影 "
                f"{current_proj.stage_task_id if current_proj is not None else '无'}），"
                "已拒绝进入安全门，请重新加载目标任务"
            )
            return None

        # 若列表选中项与已加载投影不一致（选择≠加载），拒绝携带任何确认进门，提示先加载。
        selected_sid = str(self._vm.selected_stage_task_id or "")
        if selected_sid and selected_sid != target_sid:
            _emit_local_refusal(
                f"当前列表选中任务 {selected_sid} 与已加载任务 {target_sid} 不一致（尚未加载选中项），"
                "已拒绝继续测量；请先加载目标任务再确认"
            )
            return None

        # 调用安全门前冻结本次确认快照（已在 snapshot 中隔离）；若确认被本次尝试消费
        # （进入测量、通过门恢复或另建新任务），尝试结束后显式复位全部确认供下一次尝试重勾；
        # 若仅在矩阵阶段被拒（未进入尝试），保留当前勾选供操作者核对补勾，显示与传入值一致。
        if use_restored_entry:
            outcome = self._vm.continue_with_restored_config(
                confirmations=snapshot, stage_task_id=target_sid
            )
        else:
            outcome = self._vm.continue_measurement(
                confirmations=snapshot,
                config_action=config_action,
                stage_task_id=target_sid,
            )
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
            self.confirmationsReset.emit()
        self.changed.emit()
        self.continueFinished.emit(out_map)
        return outcome

    def reset_loaded(self) -> None:
        """窗口运行复位时清除本地加载投影（不触碰端口存储）。"""
        self._vm.clear_loaded_task()
        self._load_generation += 1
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
