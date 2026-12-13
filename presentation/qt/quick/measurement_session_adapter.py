"""共享页面会话的 QML 控制面适配器（PG-05 E1）。

Widgets 页面直接消费 :mod:`presentation.qt.measurement_page_session` 的快照；独立
QML 窗口不能直接消费 Python 对象，因此由本适配器把同一快照映射成
``ControlAdapter.publish`` 的参数与动作门禁结论。适配器只做 QML 属性载荷与页面
专属输入的合成，**不含**第二份会话状态：所有状态与计数都来自
:class:`presentation.qt.measurement_page_session.MeasurementPageSession`。

本模块纯 Python：不导入 PySide6、不创建 QObject、不持有 QML 对象。QML 类型与
``workspace`` 绑定仍留在 ``presentation/qt/quick/measurement_session.py``，那里只
把适配器结果原样发布给 ``ControlAdapter``，页面专属弹窗与图表绑定也留在视图层。
"""

from __future__ import annotations

from typing import Any

from ..measurement_page_session import (
    MeasurementPageSession,
    PageControlState,
    action_allowed,
    control_state,
)


class QuickMeasurementSessionAdapter:
    """把共享会话快照适配成 Quick 控制面载荷的唯一入口。"""

    def __init__(self, session: MeasurementPageSession) -> None:
        if not isinstance(session, MeasurementPageSession):
            raise TypeError("session 必须是 MeasurementPageSession")
        self._session = session

    @property
    def session(self) -> MeasurementPageSession:
        return self._session

    def controls(
        self,
        *,
        start_enabled: bool,
        stop_enabled: bool,
        ready: bool = True,
        stage_blocked: bool = False,
        terminal_as_idle: bool = False,
    ) -> dict[str, Any]:
        """返回 ``ControlAdapter.publish`` 的参数载荷（键与参数名逐项一致）。"""
        control = control_state(
            self._session.snapshot(),
            start_enabled=start_enabled,
            stop_enabled=stop_enabled,
            ready=ready,
            stage_blocked=stage_blocked,
            terminal_as_idle=terminal_as_idle,
        )
        return {
            "start": control.start,
            "stop": control.stop,
            "load": control.load,
            "status": control.status,
            "confirming": control.confirming,
        }

    def control_state(
        self,
        *,
        start_enabled: bool,
        stop_enabled: bool,
        ready: bool = True,
        stage_blocked: bool = False,
        terminal_as_idle: bool = False,
    ) -> PageControlState:
        """返回与 ``controls()`` 同源的完整控制面结论（Widgets 对照使用）。"""
        return control_state(
            self._session.snapshot(),
            start_enabled=start_enabled,
            stop_enabled=stop_enabled,
            ready=ready,
            stage_blocked=stage_blocked,
            terminal_as_idle=terminal_as_idle,
        )

    def allows(
        self,
        action: str,
        *,
        start_enabled: bool,
        stop_enabled: bool,
        ready: bool = True,
        stage_blocked: bool = False,
        terminal_as_idle: bool = False,
        stage_matches: bool = True,
        dialog_blocked: bool = False,
    ) -> bool:
        """QML 动作门禁；与 Widgets 页面共用 ``action_allowed`` 的唯一实现。"""
        control = self.control_state(
            start_enabled=start_enabled,
            stop_enabled=stop_enabled,
            ready=ready,
            stage_blocked=stage_blocked,
            terminal_as_idle=terminal_as_idle,
        )
        return action_allowed(
            self._session.snapshot(),
            control,
            action,
            stage_matches=stage_matches,
            dialog_blocked=dialog_blocked,
        )


__all__ = ["QuickMeasurementSessionAdapter"]
