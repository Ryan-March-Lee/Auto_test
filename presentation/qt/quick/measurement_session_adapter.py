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

from collections.abc import Callable
from typing import Any

from ..calibration_selection import CalibrationSelection
from ..measurement_page_session import (
    MeasurementPageSession,
    PageControlState,
    action_allowed,
    control_state,
)
from ..measurement_state import MeasurementStatus


class QuickCalibrationSelectionAdapter:
    """把共享校准选择规则映射成 Quick 会话要发布的载荷（PG-05 E2）。

    选择状态由 Quick 会话持有的 :class:`CalibrationSelection` 唯一提供；本适配器
    只读该状态，不保存第二份选择，也不生成 digest。驱动模式是 Quick 页面的专属
    输入，由视图以 provider 传入，适配器只把它合成进同一组共享规则。
    """

    def __init__(
        self,
        *,
        owner: str,
        selection: Callable[[], CalibrationSelection],
        requires_driver_mapping: Callable[[], bool],
    ) -> None:
        if not isinstance(owner, str):
            raise TypeError("owner 必须是字符串")
        if not owner.strip():
            raise ValueError("owner 不能为空")
        if not callable(selection) or not callable(requires_driver_mapping):
            raise TypeError("selection/requires_driver_mapping 必须是可调用对象")
        self._owner = owner.strip()
        self._selection = selection
        self._requires_driver_mapping = requires_driver_mapping

    @property
    def owner(self) -> str:
        return self._owner

    @property
    def selection(self) -> CalibrationSelection:
        """当前选择状态；由视图持有并替换，适配器不缓存。"""
        value = self._selection()
        if not isinstance(value, CalibrationSelection):
            raise TypeError("selection provider 必须返回 CalibrationSelection")
        return value

    def _requires_driver(self) -> bool:
        return bool(self._requires_driver_mapping())

    def load_tooltip_text(self) -> str:
        """``loadToolTip`` 的文本；与 Widgets 页共用同一口径。"""
        return self.selection.load_tooltip(
            requires_driver_mapping=self._requires_driver()
        )

    def start_block_reason(self) -> str | None:
        """启动前必需输入提示；齐备时为 ``None``。"""
        return self.selection.prompt(
            self._owner, requires_driver_mapping=self._requires_driver()
        )

    def request_fields(self) -> dict[str, Any]:
        """``StartMeasurementRequest.from_session`` 的校准输入关键字参数。"""
        return self.selection.launch_inputs(
            requires_driver_mapping=self._requires_driver()
        ).request_fields()

    def input_checks(self, *, driver_row_when_unused: str | None = None):
        """控制台校准输入检查行；无驱放时映射行可省略或标为可选。"""
        return self.selection.input_checks(
            requires_driver_mapping=self._requires_driver(),
            driver_row_when_unused=driver_row_when_unused,
        )


class QuickMeasurementSessionAdapter:
    """把共享会话快照适配成双端控制面载荷的唯一入口。

    控制面的布尔结论仍由 :func:`control_state` 计算；``busy`` 与 ``status`` 是页面传入
    的 controller 事实（线程仍在收尾、页面自己的状态文案投影），由本适配器在**同一处**
    收窄"开始/加载"，使 Widgets 页面与 Quick 会话不再各写一份终态收尾窗口的合成。
    """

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
        busy: bool = False,
        status: Any = None,
    ) -> dict[str, Any]:
        """返回 ``ControlAdapter.publish`` 的参数载荷（键与参数名逐项一致）。"""
        control = self.control_state(
            start_enabled=start_enabled,
            stop_enabled=stop_enabled,
            ready=ready,
            stage_blocked=stage_blocked,
            terminal_as_idle=terminal_as_idle,
            busy=busy,
            status=status,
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
        busy: bool = False,
        status: Any = None,
    ) -> PageControlState:
        """返回与 ``controls()`` 同源的完整控制面结论（Widgets 对照使用）。

        ``busy`` 只关闭“开始/加载”：业务已到终态但 worker 尚未收完线程时，端口仍
        不能交接；停止不受影响，它本来就只在活动测量时可用。``status`` 是页面自己的
        状态文案投影（例如别页运行中显示“等待测量”），省略时取共享快照。
        """
        if not isinstance(busy, bool):
            raise TypeError("busy 必须是 bool")
        if status is not None and not isinstance(status, MeasurementStatus):
            raise TypeError("status 必须是 MeasurementStatus 或 None")
        control = control_state(
            self._session.snapshot(),
            start_enabled=start_enabled,
            stop_enabled=stop_enabled,
            ready=ready,
            stage_blocked=stage_blocked,
            terminal_as_idle=terminal_as_idle,
        )
        if not busy and status is None:
            return control
        return PageControlState(
            start=control.start and not busy,
            stop=control.stop,
            load=control.load and not busy,
            status=control.status if status is None else status,
            confirming=control.confirming,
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
        busy: bool = False,
        status: Any = None,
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
            busy=busy,
            status=status,
        )
        return action_allowed(
            self._session.snapshot(),
            control,
            action,
            stage_matches=stage_matches,
            dialog_blocked=dialog_blocked,
        )


__all__ = [
    "QuickCalibrationSelectionAdapter",
    "QuickMeasurementSessionAdapter",
]
