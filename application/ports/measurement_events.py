"""测量用例发布事件的 Qt 无关协议。"""

from __future__ import annotations

from typing import Protocol


class EventSink(Protocol):
    def publish(self, event: "MeasurementEventType") -> None:
        """接收事件；实现不得要求 Qt。"""


# 先定义协议，再绑定运行时类型，避免 application.dto 与 application.ports
# 的包初始化互相等待；get_type_hints(EventSink.publish) 依赖该名称存在。
from application.dto.measurement_events import MeasurementEventType  # noqa: E402


__all__ = ["EventSink"]
