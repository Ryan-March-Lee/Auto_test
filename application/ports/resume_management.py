"""断点续测发现/管理端口（S1.1 首次定型）。

- 只读发现/加载只返回阶段任务视图，不依赖仪器端口，不触发任何仪器动作；
- 命名、删除与重新开始属于管理写入服务，必须与 S1.4 所有权/存储锁协调；
  重新开始创建新阶段任务，原存档与进度保持不变；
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
        """命名目标阶段任务并返回更新后的摘要。"""

    def delete_task(self, request: DeleteResumeTaskRequest) -> None:
        """删除目标阶段任务存档，不影响同一运行容器其它阶段任务。"""

    def restart_task(self, request: RestartResumeTaskRequest) -> ResumeTaskDetail:
        """以新阶段任务重新开始；原阶段任务存档与进度保持不变。"""


__all__ = ["ResumeDiscoveryPort", "ResumeManagementPort"]
