"""断点续测阶段任务存档端口（S1.1 首次定型）。

只读端口与写入端口分离：浏览/发现/加载只依赖 :class:`ResumeReadOnlyStorePort`，
不得触发任何写操作、仪器动作或自动续测。``SqliteResumeStore``（S1.2 实现）是
点、进度、完成标记、扫描轮次、冻结正文以及 ``TaskDeliveryStatus``/``REPAIRING``
（含持久 ``delivery_reason``）的唯一写者；每次写操作只作用于目标 ``stage_task_id``，
不得读写或改写同一运行容器内其它阶段任务的行。

只读打开与错误分类契约（S1.4c 核对，签名不变）：

- 只读连接统一使用 ``file:<resolved>?mode=ro`` URI（``uri=True``，禁 ``immutable=1``）
  并设 ``PRAGMA query_only=ON``、``PRAGMA foreign_keys=ON`` 与只读 ``busy_timeout``；
  不执行 ``journal_mode``/``synchronous``/``wal_checkpoint`` 或任何 DDL，不自动补表、
  不依赖 keeper 连接，关闭时不主动 checkpoint。主库与已提交未 checkpoint 的 ``-wal``
  字节保持不变；``-shm`` 属 SQLite 共享内存文件，允许按平台语义创建或更新。
- 只读版本兼容：``"1"``/``"2"``（12 张基础表齐全，不要求也不创建墓碑表）与当前定版版本可读；
  未知版本、缺失或空白版本元数据统一受控抛 ``ResumeStoreError``（``reason_code``
  标明 ``version_unsupported``/``schema_version_missing``/``schema_tables_missing``），
  绝不补表或改写文件；存储 schema 层函数自身抛出的 ``ResumeSchemaError`` 在 store
  只读边界同样转换为带原 ``reason_code`` 的 ``ResumeStoreError``。
- 坏库/结构或内容损坏抛 ``ResumeStoreCorruptionError``（``ResumeStoreError`` 子类）或
  ``ResumeStoreError``（``reason_code='store_read_error'``），保留现场不改写。
- ``read_only=True`` 实例的所有写方法在打开任何写连接前抛 ``ResumeStoreError``
  （``reason_code='read_only_store'``）且零文件副作用；只读方法不写行、不改判 ACTIVE
  尝试、不取会话锁。库文件不存在时 ``list_tasks()`` 保持返回空元组 ``()`` 的既有语义，
  按 ``stage_task_id`` 的读方法抛 ``ResumeStoreError``。
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable
from typing import Any, Mapping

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
    """阶段任务存档端口错误基类；``reason_code`` 为可选稳定机器可读原因码。"""

    def __init__(
        self,
        message: str,
        *,
        stage_task_id: str | None = None,
        operation: str | None = None,
        reason_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.stage_task_id = stage_task_id
        self.operation = operation
        self.reason_code = reason_code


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
        """同一事务创建阶段任务、冻结不可变计划网格/正文并初始化为 MEASURING。"""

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

    def close_stale_active_attempts(
        self,
        run_id: str,
        *,
        stage_task_id: str | None = None,
    ) -> tuple[AttemptRecord, ...]:
        """单事务原子关闭指定容器（或指定阶段）内遗留的 ``ACTIVE`` 尝试。

        仅将 ``outcome='active'`` 的尝试转为 ``INTERRUPTED``（``ended_at=None``，
        关联中断 ``interrupted_at=None, time_known=False, reason_known=False,
        kind=None, abnormal=True``，``recovery_position`` 取该阶段最后成功提交位置），
        在一个事务内整批提交或整体回滚；不改已结束尝试、点/进度/完成标记、``recoveries``
        或其它 ``run_id`` 的行。若传入 ``stage_task_id`` 归属容器与 ``run_id`` 不符
        抛 ``ResumeStoreError``。返回本次新关闭的尝试元组（无遗留 ACTIVE 时为 ``()``）。
        调用方必须先取得该容器排他测量租约并持有有效租约凭证（见管理服务私有重整入口）。
        不在 :class:`ResumeReadOnlyStorePort` 暴露。
        """

    def retire_unfinished_task(
        self,
        stage_task_id: str,
        *,
        reason_code: str = "unfinished_stage_retired",
    ) -> str:
        """只由管理服务在会话守卫与存储锁内调用的未完成阶段删除原语。

        先查墓碑再读活动行：墓碑已存在且身份自洽（`stage_task_id`/`run_id`/`stage` 与
        请求一致、`original_created_at`/`retired_at`/`delete_operation_id`/`reason_code`
        非空、`audit_digest` 为 64 位小写 hex）且活动行已消失时，直接幂等返回既有
        `delete_operation_id`（零写入、不改墓碑任何字段）；墓碑字段不自洽抛
        `tombstone_identity_conflict`，墓碑与活动行并存抛 `tombstone_active_conflict`。

        墓碑不存在时才读活动行：不存在抛 `stage_task_not_found`；行身份不符抛
        `tombstone_identity_conflict`；随后在同一 `BEGIN IMMEDIATE` 事务内依次核验：
        目标冻结正文完整性（损坏/读取失败拒绝）、写 schema 版本与墓碑表就绪、
        `delivery_states` 与 `stage_tasks.delivery_status` 镜像一致（不一致抛
        `delivery_state_conflict`）、交付态必须为 `TaskDeliveryStatus.MEASURING`
        （其余五态一律 `delivery_state_not_measuring`）、无 `outcome='active'` 未核清
        尝试（`active_attempt_unresolved`，不改写尝试状态）、无测量完成事实且最新
        尝试非 `completed`（`measurement_already_complete`）、`publish_intents`
        行数为 0（任意状态，`publish_intent_exists`）。生命周期 `STOPPED`/
        `INTERRUPTED`/`PROTECTION_BLOCKED` 在满足上述守卫时不拒删、不伪造 `STOP`。

        放行时先统计 12 张 `TASK_SCOPED_TABLES` 删前 `COUNT(*)`，按顺序先删 11 张子表
        （游标 `rowcount` 与删前计数逐一核对）再最后删 `stage_tasks`，同事务写入
        `retired_stage_task_ids` 8 列墓碑（`original_created_at` 逐字取删前 `created_at`，
        `retired_at` 取首次删除时钟，11 键 canonical JSON SHA-256 `audit_digest`）并在
        提交前复核目标 12 表计数均为 0、墓碑恰 1 行。任一步失败整体回滚；同
        `stage_task_id`（含新 `created_at`）不得经 `create_task` 复用。不触碰兄弟阶段、
        manifest、正式结果/校准/CSV/报告或容器文件。本方法不在 `ResumeReadOnlyStorePort` 暴露。

        异常承诺：原语拒绝、内部 SQLite `OperationalError`/其它 `sqlite3.Error`（回滚后
        统一包装，保留 `__cause__` 原始原因链）及事务内运行期故障均以带非空 `reason_code`
        的 `ResumeStoreError` 抛出；守卫段存档域内容损坏（`ResumeContractError`/`ValueError`/
        `TypeError`/`KeyError`）归一为 `ResumeStoreCorruptionError`（`reason_code` 如
        `store_corrupt`）；已有带非空 `reason_code` 的 `ResumeStoreError` 原样重抛并保留
        原 traceback，绝不裸漏 `sqlite3.Error`。
        """


@runtime_checkable
class FormalPublishStorePort(ResumeStorePort, Protocol):
    """S4.1 正式发布资格/发布意图扩展端口（不改变 S1.1 ``ResumeStorePort`` 方法集）。"""

    def read_formal_publish_snapshot(self, stage_task_id: str) -> Mapping[str, Any]:
        """读取目标阶段的固定元数据、网格、轮次、点与保护/完成事实。"""

    def create_publish_intent(self, intent: Mapping[str, Any]) -> Mapping[str, Any]:
        """在同一事务重验资格并持久化完整 pending/unresolved 发布意图。"""

    def read_stage_task_presence(self, stage_task_id: str) -> Mapping[str, Any]:
        """只读返回目标 ``stage_task_id`` 在 ``stage_tasks``/墓碑表中的存在事实。"""

    def read_publish_intents(
        self, stage_task_id: str
    ) -> tuple[Mapping[str, Any], ...]:
        """只读返回目标阶段任务自己的发布意图。"""

    def mark_publish_intent(
        self, stage_task_id: str, operation_id: str, *, status: str,
        reason: str | None = None,
    ) -> Mapping[str, Any]:
        """只更新目标意图状态，不改变任务交付状态与八列预计算值。"""

    def record_unresolved_publish_intent(
        self,
        stage_task_id: str,
        *,
        reason: str,
        operation_id: str | None = None,
        precomputed_intent: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any] | None:
        """持久/保持目标阶段 ``unresolved`` intent；墓碑/已删行拒绝写入。"""

    def mark_publish_intent_conflict_unresolved(
        self,
        stage_task_id: str,
        *,
        reason: str,
        operation_id: str | None = None,
    ) -> Mapping[str, Any] | None:
        """仅将库内已有 intent 行标 ``unresolved``（保留八列原值、不插新行、保留版本/墓碑拒绝）。"""

    def preflight_publish_integrity(self, stage_task_id: str) -> Mapping[str, Any]:
        """只读完整性预检（临时快照副本 ``PRAGMA quick_check``，原库零写零 checkpoint）。

        任何发布/恢复/对账写动作（正文、manifest、状态、intent）前必须先通过本预检；
        目标 ``delivery_status`` 非法时原样返回字符串而不抛枚举转换异常。
        """


__all__ = [
    "FormalPublishStorePort",
    "ResumeReadOnlyStorePort",
    "ResumeStoreCorruptionError",
    "ResumeStoreError",
    "ResumeStorePort",
]
