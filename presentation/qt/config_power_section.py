"""Widgets 电源分区的 QWidget 容器适配。

上电计划、候选路由与漏极路由已经迁到 :mod:`presentation.qt.power_form_state`：
:class:`PowerPlanState`、:class:`PowerFormState` 及其状态辅助不依赖 QWidget，
Widgets 页面与独立 QML 编辑会话直接消费同一实现。本模块只保留
:class:`PowerFormSection`，把共享状态挂进 Widgets 页面的控件树，不再构建任何可见
的电源表单。

页面传进来的输入都是显式声明的结构（见 :data:`PowerSupplySources` 与
:data:`PowerSupplyChoices`）：键是电源键，值是配置条目里本模块要显示的字段。字段的
回填仍归 :mod:`presentation.qt.config_projection`，正式配置编写归
:mod:`application.configuration_authoring`，正式校验在
:mod:`domain.configuration.rules` 与 :mod:`infrastructure.config.validation`。
"""

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QWidget

from .power_form_state import (
    PowerSupplyChoices,
    PowerSupplySources,
    _PowerFormState,
)

__all__ = ["PowerFormSection"]


class PowerFormSection(QWidget, _PowerFormState):
    """Compatibility container for the Widgets power page."""

    plan_changed = Signal(str, str, str, bool)

    def __init__(self, *, sources: PowerSupplySources, choices: PowerSupplyChoices,
                 driver_plan_active=True, dut_power_plan=None, driver_power_plan=None,
                 drain_channel=None, parent=None):
        QWidget.__init__(self, parent)
        self._initialize_power_form(
            sources=sources, choices=choices, driver_plan_active=driver_plan_active,
            dut_power_plan=dut_power_plan, driver_power_plan=driver_power_plan,
            drain_channel=drain_channel,
        )
