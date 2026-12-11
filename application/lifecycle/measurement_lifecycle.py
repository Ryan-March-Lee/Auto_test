"""单次测量的控制生命周期状态机。

状态模型边界（PG-04 F2）：``MeasurementLifecycle`` 是**测量控制状态**的唯一所有者。
它只存在于一次测量运行的内存中（准备 → 运行 → 等待继续 → 停止 → 终态），不写运行
目录，也不出现在 manifest：

- 持久化的运行与阶段事实由 ``domain.run.models`` 的 ``RunStatus`` / ``StageStatus``
  拥有，本模块不维护运行身份、阶段结果或归档状态。
- 仪器物理资源与安全清理顺序由 ``instrument.ports.InstrumentState`` 拥有，本模块
  不感知端口状态，也不触发任何硬件动作。
- ``stop_intent`` 只记录“已经请求过停止”这一事实，清理顺序、结果记账与持久化都不在
  本模块决定。三者语义不同，禁止合并成一个枚举。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from application.dto.measurement_results import MeasurementStatus


class StopIntent(str, Enum):
    """用户停止意图。

    ``STOP`` 与 ``NORMAL`` 同值同义：``NORMAL`` 是合并紧急停止前遗留的兼容别名
    （见提交 “refactor: 合并停止测量与紧急停止”），不表示第二种停止语义。清理顺序
    只取决于“是否已请求停止”，不取决于具体成员。
    """

    STOP = "stop"
    NORMAL = "stop"


@dataclass(frozen=True)
class MeasurementLifecycle:
    """一次测量的控制状态快照；不可变，每次转换返回新实例。

    ``WAITING_FOR_CONTINUE`` 只由运行态进入，可回到运行态，也可直接转入停止、失败
    或取消；一旦登记 ``stop_intent``，后续停止请求就是幂等的 no-op，已经开始的清理
    不会被重复触发。
    """

    status: MeasurementStatus = MeasurementStatus.IDLE
    stop_intent: StopIntent | None = None
    reason: str | None = None
    error: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.status, MeasurementStatus):
            raise TypeError("status 必须是 MeasurementStatus")
        if self.stop_intent is not None and not isinstance(self.stop_intent, StopIntent):
            raise TypeError("stop_intent 必须是 StopIntent 或 None")

    def transition(
        self,
        status: MeasurementStatus,
        *,
        reason: str | None = None,
        error: str | None = None,
    ) -> "MeasurementLifecycle":
        if not isinstance(status, MeasurementStatus):
            raise TypeError("status 必须是 MeasurementStatus")
        allowed = {
            MeasurementStatus.IDLE: {MeasurementStatus.PREPARING},
            MeasurementStatus.PREPARING: {
                MeasurementStatus.RUNNING, MeasurementStatus.STOPPING,
                MeasurementStatus.FAILED, MeasurementStatus.CANCELLED,
            },
            MeasurementStatus.RUNNING: {
                MeasurementStatus.RUNNING, MeasurementStatus.WAITING_FOR_CONTINUE,
                MeasurementStatus.STOPPING, MeasurementStatus.COMPLETED,
                MeasurementStatus.FAILED, MeasurementStatus.CANCELLED,
            },
            MeasurementStatus.WAITING_FOR_CONTINUE: {
                MeasurementStatus.RUNNING, MeasurementStatus.STOPPING,
                MeasurementStatus.FAILED, MeasurementStatus.CANCELLED,
            },
            MeasurementStatus.STOPPING: {
                MeasurementStatus.CANCELLED,
                MeasurementStatus.FAILED,
            },
            MeasurementStatus.COMPLETED: set(),
            MeasurementStatus.FAILED: set(),
            MeasurementStatus.CANCELLED: set(),
            # 历史结果中可能出现的终止状态；当前运行不再产生，只作为终态保留。
            MeasurementStatus.EMERGENCY_STOPPED: set(),
        }
        if status not in allowed[self.status]:
            raise ValueError(f"状态 {self.status.value} 不能转换为 {status.value}")
        if status is MeasurementStatus.CANCELLED and (
            not isinstance(reason, str) or not reason.strip()
        ):
            raise ValueError("取消必须提供原因")
        if status is MeasurementStatus.FAILED and (
            not isinstance(error, str) or not error.strip()
        ):
            raise ValueError("失败状态必须提供错误信息")
        intent = self.stop_intent
        return MeasurementLifecycle(status, intent, reason, error)

    def prepare(self) -> "MeasurementLifecycle":
        return self.transition(MeasurementStatus.PREPARING)

    def start(self) -> "MeasurementLifecycle":
        return self.transition(MeasurementStatus.RUNNING)

    def wait_for_continue(self) -> "MeasurementLifecycle":
        return self.transition(MeasurementStatus.WAITING_FOR_CONTINUE)

    def continue_running(self) -> "MeasurementLifecycle":
        return self.transition(MeasurementStatus.RUNNING)

    def request_stop(self, reason: str) -> "MeasurementLifecycle":
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("停止原因不能为空")
        if self.stop_intent is not None:
            return self
        intent = StopIntent.STOP
        if self.status is MeasurementStatus.STOPPING:
            # 已有停止事实来自外部收尾时只登记意图：首个原因和失败事实是诊断依据，
            # 重复请求不得覆盖；只有原因为空时才补入本次原因。
            return MeasurementLifecycle(
                self.status, intent, self.reason or reason, self.error
            )
        state = self.transition(MeasurementStatus.STOPPING, reason=reason)
        return MeasurementLifecycle(state.status, intent, reason, state.error)

    def worker_stopped(self, reason: str = "") -> "MeasurementLifecycle":
        final_reason = reason.strip() or self.reason or "用户停止"
        return self.transition(MeasurementStatus.CANCELLED, reason=final_reason)

    def complete(self) -> "MeasurementLifecycle":
        return self.transition(MeasurementStatus.COMPLETED)

    def fail(self, error: str) -> "MeasurementLifecycle":
        return self.transition(MeasurementStatus.FAILED, error=error)
