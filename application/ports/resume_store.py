"""断点续测阶段任务存档端口（S1.1 首次定型）。

只读端口与写入端口分离：浏览/发现/加载只依赖 :class:`ResumeReadOnlyStorePort`，
不得触发任何写操作、仪器动作或自动续测。``SqliteResumeStore``（S1.2 实现）是
点、进度、完成标记、扫描轮次、冻结正文以及 ``TaskDeliveryStatus``/``REPAIRING``
（含持久 ``delivery_reason``）的唯一写者；每次写操作只作用于目标 ``stage_task_id``，
不得读写或改写同一运行容器内其它阶段任务的行。
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from application.dto.resume import (
    CreateResumeTaskRequest,
    DeliveryTransitionRequest,
    FrozenDocument,
    FrozenDocumentKind,
    PointCommitResult,
    ResumeTaskDetail,
    ResumeTaskSummary,
)
from domain.resume.models import (
    AttemptRecord,
    CommittedPoint,
    CompletionMarkers,
    DeliveryTransitionDecision,
    InterruptionRecord,
    ProgressSnapshot,
    ProtectionRecord,
    RecoveryRecord,
    ScanRound,
)


class ResumeStoreError(RuntimeError):
    """阶段任务存档端口错误基类。"""

    def __init__(
        self,
        message: str,
        *,
        stage_task_id: str | None = None,
        operation: str | None = None,
    ) -> None:
        super().__init__(message)
        self.stage_task_id = stage_task_id
        self.operation = operation


class ResumeStoreCorruptionError(ResumeStoreError):
    """存档损坏或校验失败；只读查看仍可定位既有行，继续/写入必须拒绝。"""


@runtime_checkable
class ResumeReadOnlyStorePort(Protocol):
    """只读发现/浏览/加载端口：无写入方法，不依赖仪器端口。"""

    def list_tasks(self) -> tuple[ResumeTaskSummary, ...]:
        """列出阶段任务只读摘要（不改变任何状态、不触发仪器）。"""

    def load_task(self, stage_task_id: str) -> ResumeTaskDetail:
        """加载目标阶段任务的只读明细。"""

    def read_summary(self, stage_task_id: str) -> ResumeTaskSummary:
        """读取目标阶段任务摘要。"""

    def read_progress(self, stage_task_id: str) -> ProgressSnapshot:
        """读取目标阶段任务最后一次成功提交的进度快照。"""

    def read_formal_result_round(self, stage_task_id: str) -> ScanRound:
        """读取目标阶段任务唯一完成且非保护的有效轮次。"""

    def read_frozen_document(
        self, stage_task_id: str, kind: FrozenDocumentKind
    ) -> FrozenDocument:
        """按数据库内正文恢复目标阶段任务冻结配置/校准，不依赖原来源文件。"""


@runtime_checkable
class ResumeStorePort(ResumeReadOnlyStorePort, Protocol):
    """阶段任务存档完整端口；所有写方法只作用于目标 stage_task_id。"""

    def create_task(self, request: CreateResumeTaskRequest) -> ResumeTaskDetail:
        """同一事务创建阶段任务、冻结正文并初始化 TaskDeliveryStatus.MEASURING。"""

    def commit_point(
        self,
        stage_task_id: str,
        point: CommittedPoint,
        *,
        markers: CompletionMarkers,
        scan_round: ScanRound,
    ) -> PointCommitResult:
        """单事务写入有效点、进度、完成标记与轮次并返回最后成功提交位置。

        同一逻辑点（含 stage_task_id/类型/逻辑坐标/轮次）的重试按稳定身份幂等，
        不重复计入进度或正式结果；未完整/无效点不计数。
        """

    def transition_delivery_status(
        self, request: DeliveryTransitionRequest
    ) -> DeliveryTransitionDecision:
        """唯一写入 TaskDeliveryStatus（含持久 delivery_reason）的入口。

        冲突时保持当前状态不改写并持久 unresolved 意图元数据；拒绝时状态不变。
        """

    def save_scan_round(self, stage_task_id: str, scan_round: ScanRound) -> None:
        """保存/追加目标阶段任务扫描轮次（旧轮次只读可查看，不原地改写）。"""

    def save_attempt(self, stage_task_id: str, attempt: AttemptRecord) -> None:
        """保存目标阶段任务尝试记录。"""

    def save_interruption(
        self, stage_task_id: str, interruption: InterruptionRecord
    ) -> None:
        """保存目标阶段任务中断记录（含未知时间/原因标记）。"""

    def save_recovery(self, stage_task_id: str, recovery: RecoveryRecord) -> None:
        """保存目标阶段任务恢复记录与恢复起点。"""

    def save_protection(self, stage_task_id: str, protection: ProtectionRecord) -> None:
        """保存目标阶段任务保护状态与触发频点/轮次。"""

    def update_display_name(self, stage_task_id: str, display_name: str) -> ResumeTaskSummary:
        """修改目标阶段任务显示名称，不影响其它阶段任务。"""

    def delete_task(self, stage_task_id: str) -> None:
        """删除目标阶段任务存档；由管理服务与所有权/存储锁协调后调用。"""


__all__ = [
    "ResumeReadOnlyStorePort",
    "ResumeStoreCorruptionError",
    "ResumeStoreError",
    "ResumeStorePort",
]
