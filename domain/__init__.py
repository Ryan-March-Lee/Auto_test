"""纯 Python 领域模型。

测量结果的唯一正式契约在 ``application.dto.measurement_results``；本包只保留运行
契约与测试方案模型。

运行、测量控制与仪器资源三类状态各有唯一所有者：持久化运行与阶段状态在
``domain.run.models``，测量控制生命周期在 ``application.lifecycle.measurement_lifecycle``，
仪器物理资源状态在 ``instrument.ports.InstrumentState``。本包不再承载运行会话状态机。
"""

from .models import RunContext, TestPlan

__all__ = [
    "RunContext",
    "TestPlan",
]
