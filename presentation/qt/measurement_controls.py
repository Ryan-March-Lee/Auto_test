"""三个测量页面共享的按钮可用性绑定（GUI 重构步骤 10）。

页面只声明自己支持哪些动作（开始、停止）；本模块把 controller 的只读状态快照
映射成这些动作的可用性，并写到页面提供的按钮上。状态判据仍来自
:class:`presentation.qt.measurement_controller_contract.ControllerState`
与 :class:`presentation.qt.measurement_state.MeasurementViewState`，这里不新增第二套
测量状态机。

本模块是纯 Python：不导入 PySide6、不连接 signal、不启动或停止 worker，也不改变
测量线程与硬件清理流程。页面仍负责自己的接线图、日志、归档和结果展示。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from .measurement_state import MeasurementKind, MeasurementStatus


class MeasurementAction(str, Enum):
    """测量页面可以声明支持的控制动作。"""

    START = "start"
    STOP = "stop"
    RESTART = "restart"


#: 开始按钮默认文案与加载未完成阶段任务后的续测文案。
START_BUTTON_TEXT = "开始测试"
CONTINUE_BUTTON_TEXT = "继续测量"
RESTART_BUTTON_TEXT = "重新开始"


def start_button_text(resume_loaded: bool = False) -> str:
    """主操作按钮文案：未加载未完成任务为「开始测试」，加载后为「继续测量」。"""
    if not isinstance(resume_loaded, bool):
        raise TypeError("resume_loaded 必须是 bool")
    return CONTINUE_BUTTON_TEXT if resume_loaded else START_BUTTON_TEXT


@runtime_checkable
class EnableSink(Protocol):
    """按钮只需要的最小接口；Qt ``QPushButton`` 直接满足。"""

    def setEnabled(self, enabled: bool) -> None:
        ...


@dataclass(frozen=True)
class MeasurementControlAvailability:
    """一次控制按钮可用性结论；只描述按钮，不描述测量业务状态。"""

    enabled: frozenset[MeasurementAction] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "enabled", frozenset(self.enabled))
        for action in self.enabled:
            if not isinstance(action, MeasurementAction):
                raise TypeError("enabled 只能包含 MeasurementAction")

    def is_enabled(self, action: MeasurementAction) -> bool:
        if not isinstance(action, MeasurementAction):
            raise TypeError("action 必须是 MeasurementAction")
        return action in self.enabled


_MISSING = object()


def _state_snapshot(state: Any) -> tuple[MeasurementKind | None, MeasurementStatus, bool]:
    """读取 controller 状态快照；缺少 ``is_active`` 时按状态推导（ViewState 也适用）。

    用户可见行为只取决于“是不是本页面的活动测量”：前者来自
    ``ControllerState.is_active``（或 ``MeasurementViewState.status``）。缺少
    ``is_active`` 的属性才按状态推导；属性存在但不是 ``bool``（包括显式 ``None``）
    视为调用方契约错误并抛 ``TypeError``，避免把 ``"false"`` 之类的值当真值悄悄点亮
    停止类按钮。
    """
    kind = getattr(state, "kind", None)
    if kind is not None and not isinstance(kind, MeasurementKind):
        raise TypeError("state.kind 必须是 MeasurementKind 或 None")
    status = getattr(state, "status", MeasurementStatus.IDLE)
    if not isinstance(status, MeasurementStatus):
        raise TypeError("state.status 必须是 MeasurementStatus")
    active = getattr(state, "is_active", _MISSING)
    if active is _MISSING:
        active = status is not MeasurementStatus.IDLE and not status.is_terminal
    elif not isinstance(active, bool):
        raise TypeError("state.is_active 必须是 bool 或缺失")
    return kind, status, active


def state_is_active(state: Any) -> bool:
    """只读判定：该状态是否表示“本页面的测量正在进行”。

    读数条、呼吸点等纯展示件只需要这一个结论；它们不消费 ``kind``，也不改变按钮。
    状态与 :class:`MeasurementControlPresenter` 使用同一份快照规则，避免页面各自
    推导出不同的“进行中”。
    """
    return _state_snapshot(state)[2]


def set_auxiliary_inputs_enabled(
    controls: Sequence[EnableSink], enabled: bool
) -> None:
    """按外部会话事实启用/禁用非测量动作控件。

    例如仿真运行使用固定校准结果时，手动“加载校准输入”不属于 START/STOP 测量动作，
    但页面仍需明确禁用它们。控件写入集中在本模块，页面只声明输入可用性判定。
    """
    if not isinstance(enabled, bool):
        raise TypeError("enabled 必须是 bool")
    if not isinstance(controls, Sequence):
        raise TypeError("controls 必须是控件序列")
    for control in controls:
        if not callable(getattr(control, "setEnabled", None)):
            raise TypeError("辅助输入控件必须提供 setEnabled")
    for control in controls:
        control.setEnabled(enabled)


class MeasurementControlPresenter:
    """把测量状态映射成页面声明过的控制按钮可用性。

    ``buttons`` 只登记页面实际拥有的动作；没有登记的动作不会被写入，页面因此可以
    继续保留各页自己的按钮组合。每次状态变化写入**全部**已登记动作：活动测量期间
    关闭“开始”，终止或属于其他测量时恢复“开始”并关闭停止类动作。
    """

    def __init__(
        self,
        kind: MeasurementKind,
        buttons: Mapping[MeasurementAction, EnableSink] | tuple[MeasurementAction, ...],
    ) -> None:
        if not isinstance(kind, MeasurementKind):
            raise TypeError("kind 必须是 MeasurementKind")
        if isinstance(buttons, Mapping):
            sinks = dict(buttons)
            actions = tuple(sinks)
        elif isinstance(buttons, tuple):
            sinks = {}
            actions = buttons
        else:
            raise TypeError("buttons 必须是动作元组或 MeasurementAction 到控件的映射")
        for action in actions:
            if not isinstance(action, MeasurementAction):
                raise TypeError("buttons 的键必须是 MeasurementAction")
        for action, sink in sinks.items():
            if not callable(getattr(sink, "setEnabled", None)):
                raise TypeError(f"{action.value} 对应的控件必须提供 setEnabled")
        self._kind = kind
        self._buttons = MappingProxyType(sinks)
        self._actions = frozenset(actions)

    @property
    def kind(self) -> MeasurementKind:
        return self._kind

    @property
    def supported_actions(self) -> frozenset[MeasurementAction]:
        return self._actions

    def availability(
        self, state: Any, *, resume_loaded: bool = False
    ) -> MeasurementControlAvailability:
        """计算某个 controller 状态下本页面各动作的可用性，不写控件。"""
        if not isinstance(resume_loaded, bool):
            raise TypeError("resume_loaded 必须是 bool")
        kind, _status, active = _state_snapshot(state)
        if kind is not self._kind or not active:
            enabled = {MeasurementAction.START}
            if resume_loaded:
                enabled.add(MeasurementAction.RESTART)
            return self._availability(enabled)
        return self._availability({MeasurementAction.STOP})

    def apply(
        self, state: Any, *, resume_loaded: bool = False
    ) -> MeasurementControlAvailability:
        """按 controller 状态更新已登记按钮，并返回本次可用性。"""
        availability = self.availability(state, resume_loaded=resume_loaded)
        self._write(availability)
        return availability

    def show_idle(self) -> MeasurementControlAvailability:
        """终止事件或页面初始化：恢复“开始”，关闭停止类动作。"""
        availability = self._availability({MeasurementAction.START})
        self._write(availability)
        return availability

    def _availability(
        self, actions: set[MeasurementAction]
    ) -> MeasurementControlAvailability:
        # 页面没有登记的动作不参与计算，避免把“不支持”误显示成“暂时不可用”。
        return MeasurementControlAvailability(
            frozenset(actions & self._actions)
        )

    def _write(self, availability: MeasurementControlAvailability) -> None:
        for action, sink in self._buttons.items():
            sink.setEnabled(action in availability.enabled)


__all__ = [
    "CONTINUE_BUTTON_TEXT",
    "EnableSink",
    "MeasurementAction",
    "MeasurementControlAvailability",
    "MeasurementControlPresenter",
    "RESTART_BUTTON_TEXT",
    "START_BUTTON_TEXT",
    "set_auxiliary_inputs_enabled",
    "start_button_text",
    "state_is_active",
]
