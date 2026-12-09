"""取消契约的迁移期兼容入口。

定义已下沉到 :mod:`application.ports.cancellation`；本模块只再导出同一组对象，
供尚未迁移的调用方过渡使用。G1 阶段确认无消费者后删除。
"""

from application.ports.cancellation import (
    CancellationMode,
    CancellationToken,
    MeasurementCancelled,
)

__all__ = [
    "CancellationMode",
    "CancellationToken",
    "MeasurementCancelled",
]
