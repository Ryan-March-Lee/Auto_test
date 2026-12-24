"""断点续测发现/管理端口（S1.1 首次定型）。

- 只读发现/加载只返回阶段任务视图，不依赖仪器端口，不触发任何仪器动作；
- 命名、删除与重新开始属于管理写入服务，必须与 S1.4 所有权/存储锁协调；
  重新开始由应用层在全新 ``run_id`` 运行容器创建同 ``stage`` 全新阶段任务与独立库，
  原任务存档、身份与进度保持不变；
- 阶段删除只针对目标 ``stage_task_id``，不升级为删除整个运行容器；整运行删除不进本端口；
- 任一端口都不得提供上电、射频输出或自动续测入口。
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from application.dto.resume import (
    DeleteResumeTaskRequest,
    RenameResumeTaskRequest,
    RestartResumeTaskRequest,
    ResumeTaskDetail,
    ResumeTaskSummary,
)


@runtime_checkable
class ResumeDiscoveryPort(Protocol):
    """只读发现/加载服务端口；浏览不改变任何状态。"""

    def list_incomplete_tasks(self) -> tuple[ResumeTaskSummary, ...]:
        """列出未完成/待交付阶段任务摘要，按名称、类型、进度与中断原因识别。"""

    def load_task(self, stage_task_id: str) -> ResumeTaskDetail:
        """加载目标阶段任务只读明细，不触发自动续测。"""


@runtime_checkable
class ResumeManagementPort(Protocol):
    """管理写入服务端口；与所有权/存储锁协调，不触发仪器动作。"""

    def rename_task(self, request: RenameResumeTaskRequest) -> ResumeTaskSummary:
        """命名目标阶段任务并返回更新后的摘要；仅 ``TaskDeliveryStatus.MEASURING`` 可命名。

        「命名仅限 ``MEASURING``」属 S1.4c 计划工程定案（由 Spec「未完成测量」管理语义
        推导，非用户逐字指定条款），与改名不触碰测量事实的边界一并冻结：
        ``PENDING_PUBLISH``（含已测完待发布及 ``STOPPED``/``MEASUREMENT_COMPLETE`` 生命
        周期组合）、``PENDING_DELIVERY``、``DELIVERY_FAILED``、``REPAIRING``、``DELIVERED``
        以及已墓碑化或不存在的 ``stage_task_id`` 均拒绝且 ``display_name`` 不变
        （store 层抛 ``ResumeStoreError`` ``delivery_state_not_measuring`` 等）。
        命名按「非重入会话守卫 -> 短存储锁 -> store 写事务」顺序协调：活动会话（含当前
        线程持租约）立即抛会话忙错误且不进入存储写锁；命名不创建测量租约、不关闭或改写
        尝试、不改点/进度/完成标记/发布意图或兄弟阶段，也不触发任何仪器动作。
        """

    def delete_task(self, request: DeleteResumeTaskRequest) -> None:
        """只删除目标 ``stage_task_id`` 的未完成阶段任务存档；取消零改动。

        必要条件为交付态 ``TaskDeliveryStatus.MEASURING``（非充分），且未测完、
        无 ``publish_intents``/正式结果占用、无活动会话与未核清 ``ACTIVE`` 尝试；
        生命周期 ``STOPPED``/``INTERRUPTED``/``PROTECTION_BLOCKED`` 在满足上述守卫时
        同样可删，不伪造 ``STOP``。同一事务写入持久墓碑（防 ``stage_task_id`` 复用）
        与审计摘要，保留同容器兄弟阶段、manifest、正式结果及登记、校准、CSV、报告。
        活动会话（含同线程）、未核清 ``ACTIVE``、归属不明或坏库一律拒绝保留现场。
        整运行删除不进本端口。
        """

    def restart_task(self, request: RestartResumeTaskRequest) -> ResumeTaskDetail:
        """在全新 ``run_id`` 容器创建同 ``stage`` 新阶段任务；原任务存档与进度不变。"""


__all__ = ["ResumeDiscoveryPort", "ResumeManagementPort"]
