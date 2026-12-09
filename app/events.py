"""测量事件契约的迁移期兼容入口。

定义已分别下沉到 :mod:`application.dto.measurement_events` 和
:mod:`application.ports.measurement_events`；本模块只再导出同一组对象，
供尚未迁移的调用方过渡使用。G1 阶段确认无消费者后删除。
"""

from application.dto.measurement_events import (
    CheckpointEvent,
    CompletedEvent,
    FailedEvent,
    MeasurementEvent,
    MeasurementEventType,
    MessageEvent,
    ProgressEvent,
    RealtimeDataEvent,
    RecoveryProgressEvent,
    StoppedEvent,
)
from application.ports.measurement_events import EventSink

__all__ = [
    "MeasurementEvent",
    "MeasurementEventType",
    "ProgressEvent",
    "RecoveryProgressEvent",
    "MessageEvent",
    "RealtimeDataEvent",
    "CheckpointEvent",
    "CompletedEvent",
    "StoppedEvent",
    "FailedEvent",
    "EventSink",
]
