"""运行目录仓储在应用层的端口契约。

应用层只通过本端口创建运行、读取配置快照并查询运行状态，具体的目录布局、
原子写入和校验值计算由基础设施适配器
:class:`infrastructure.persistence.run_repository.RunRepository` 实现。

这样应用层无需感知 ``runs/<run_id>/`` 的物理布局，也不会反向依赖基础设施。
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

from domain.run.models import ArtifactRecord, FileReference, RunManifest, RunStatus


ManifestMutation = Callable[[RunManifest], RunManifest]


class RunRepositoryError(RuntimeError):
    """运行仓储提交失败的基类；保留历史 ``RuntimeError`` 捕获方式。"""

    def __init__(
        self,
        message: str,
        *,
        run_id: str | None = None,
        operation: str | None = None,
        manifest_summary: Mapping[str, Any] | None = None,
        commit_state: str | None = None,
    ) -> None:
        super().__init__(message)
        self.run_id = run_id
        self.operation = operation
        self.manifest_summary = dict(manifest_summary or {})
        self.commit_state = commit_state


class RunRepositoryBusyError(RunRepositoryError, TimeoutError):
    """运行级协调在限定时间内未能取得，属于可诊断的繁忙/冲突。"""

    def __init__(
        self,
        message: str,
        *,
        run_id: str,
        operation: str,
        timeout_seconds: float,
        manifest_summary: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            run_id=run_id,
            operation=operation,
            manifest_summary=manifest_summary,
            commit_state="not_committed",
        )
        self.timeout_seconds = timeout_seconds


class RunRepositoryLockError(RunRepositoryError):
    """运行级协调不可用或释放失败；不会静默退化为无锁。"""


class RunManifestConflictError(RunRepositoryError):
    """调用方基于的 manifest 基线已过期，不能覆盖最新提交。"""

    def __init__(
        self,
        message: str,
        *,
        run_id: str,
        operation: str,
        manifest_summary: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            run_id=run_id,
            operation=operation,
            manifest_summary=manifest_summary,
            commit_state="not_committed",
        )


class RunManifestBaselineError(RunRepositoryError):
    """旧整文档写入口没有实际读取基线，不能安全地与 mutation 写者混跑。"""


class RecursiveManifestMutationError(RunRepositoryError):
    """mutation 回调不得递归调用仓储写入口。"""


class RunLayout(Protocol):
    """运行目录布局在应用层的最小视图。"""

    @property
    def run_id(self) -> str: ...

    @property
    def run_directory(self) -> Path: ...

    @property
    def config_path(self) -> Path: ...

    @property
    def resume_store_path(self) -> Path:
        """运行容器共置续测 SQLite 库的布局路径（不保证文件已存在）。"""
        ...


class RunRepositoryPort(Protocol):
    """应用层创建和读取一次运行所需的最小仓储接口。"""

    def layout(self, run_id: str) -> RunLayout:
        """返回指定运行的目录布局（目录、配置快照和 manifest 的物理位置）。"""

    def create_run(
        self,
        config: Mapping[str, Any],
        *,
        run_id: str | None = None,
        software_version: str | None = None,
        notes: str | None = None,
        product_name: str | None = None,
        now: datetime | None = None,
    ) -> tuple[RunLayout, RunManifest]:
        """创建唯一运行目录并写入不可变的 ``config.json`` 和初始 manifest。"""

    def load_manifest(self, run_id: str) -> RunManifest:
        """读取并校验指定运行的 manifest。"""

    def update_manifest(
        self,
        run_id: str,
        manifest: RunManifest,
        *,
        now: datetime | None = None,
        baseline: RunManifest | None = None,
        operation: str = "update_manifest",
        timeout: float | None = None,
    ) -> RunManifest:
        """携带实际读取基线原子写回 manifest；不隐式创建运行目录。

        ``baseline`` 必须显式提供调用方实际读取的文档。省略时只允许与磁盘最新值
        完全相同的幂等写；不再使用线程缓存猜测快照来源。
        """

    def mutate_manifest(
        self,
        run_id: str,
        mutation: ManifestMutation,
        *,
        operation: str,
        expected_status: RunStatus | None = None,
        now: datetime | None = None,
        timeout: float | None = None,
    ) -> RunManifest:
        """在运行级协调区内重读、校验、执行纯内存 mutation 并原子提交。

        ``mutation`` 只接收最新 manifest，必须返回同运行的 ``RunManifest``；
        回调内禁止慢 I/O、硬件访问和递归仓储写入。``expected_status`` 用于在
        提交前显式拒绝状态冲突，不允许基于旧快照覆盖最新状态。
        """

    def commit_stage_files(
        self,
        run_id: str,
        stage: str,
        files: Mapping[str, Any],
        *,
        result_path: str,
        description: str | None = None,
        note: str | None = None,
        now: datetime | None = None,
    ) -> FileReference:
        """按操作身份暂存全部阶段文件，齐备后统一发布引用并完成阶段。

        不覆盖已存在或已登记路径；失败补偿只移除本次发布且尚未登记的文件。
        """

    def recover_stage_result(
        self,
        run_id: str,
        stage: str,
        result_path: str,
        *,
        required_paths: tuple[str, ...],
        failure: str,
        now: datetime | None = None,
    ) -> RunManifest:
        """补登记已保存的正式结果；仅允许恢复由同一次记账失败标记的终态。

        阶段/运行仍为活跃状态时按普通完成转换；若已因 ``failure`` 的完整错误文本
        进入 ``failed``，在全部引用已登记的前提下恢复阶段并让运行回到 ``running``。
        任何其它失败/取消终态、不同结果或不同失败原因均拒绝覆盖。
        """

    def read_config(self, run_id: str, *, verify: bool = True) -> Any:
        """按 manifest 登记的校验值读取运行配置快照。"""

    def read_run_json(self, run_id: str, relative_path: str, *, verify: bool = True) -> Any:
        """按 manifest 登记的校验值读取运行目录 ``inputs/`` / ``results/`` 下的 JSON 文件。

        默认只在文件已被 manifest 登记且 SHA-256/大小一致时返回内容，供上层按各自
        语义校验快照（例如领域配置快照与硬件装配快照使用不同 schema）。文件或登记
        不存在、校验值不一致时直接失败，绝不回退到运行目录之外的文件。
        """

    def write_run_json(
        self, run_id: str, relative_path: str, payload: Any, *, overwrite: bool = False
    ) -> str:
        """原子写入运行目录 ``inputs/`` 或 ``results/`` 下的 JSON 文件。

        返回规范化后的相对路径；只允许在运行目录内写入，不允许覆盖运行目录外文件。
        默认 ``overwrite=False``，目标文件已存在时抛 ``FileExistsError``，避免阶段
        提交或拆分文件写入静默覆盖已有运行结果。
        """

    def register_file(
        self,
        run_id: str,
        path: str,
        *,
        stage: str | None = None,
        description: str | None = None,
        now: datetime | None = None,
    ) -> FileReference:
        """登记运行目录内已完成的文件并同步更新 manifest。"""

    def discard_file(
        self,
        run_id: str,
        relative_path: str,
        *,
        only_unregistered: bool = False,
    ) -> str:
        """删除运行目录内的文件并撤销 manifest 登记。

        ``only_unregistered=True`` 用于并发补登记的失败补偿：在运行锁内重新检查，
        只要路径当前已有登记就保留文件，绝不删除其它恢复操作已复用或正在使用的文件。
        其它调用保持默认的撤销语义。文件或登记不存在时按无操作处理。
        """

    def discard_run(
        self, run_id: str, *, expected_manifest: RunManifest | None = None
    ) -> str:
        """撤销整个运行目录，用于创建失败后的补偿清理与独立授权的历史整运行删除。

        只删除 ``run_id`` 对应的运行目录，不触碰其他运行、全局配置或兼容结果。
        ``expected_manifest`` 是调用方业务复核所用的实际基线；仓储在锁内重读并比较，
        过期即拒绝删除。删除先认领再隔离，清理失败保留可恢复控制记录。
        运行目录不存在时按幂等无操作处理；``run_id`` 不合法（例如包含路径穿越
        片段）或目标路径不是目录（普通文件、符号链接）时拒绝执行并抛出异常，
        避免误删运行根目录之外或非本仓储创建的内容。
        存在活动测量会话（会话排他租约仍被持有，含当前线程非重入持有）时抛
        ``RunRepositoryBusyError``（``ResumeSessionBusyError``），运行状态为
        ``running`` 或 manifest/目标目录归属不明时拒绝删除。
        认领隔离前在同一 ``mode=ro`` 读事务内采集续测库清单并与独立磁盘扫描交叉核对；
        若续测库读取失败（``store_read_error``）、损坏、归属不明或清单交叉核对失败，
        在写 ``run_delete_intent`` 与目录改名前直接抛 ``ValueError``，做到零认领、
        零事件、零改名并保留原目录全部字节。
        """

    def recover_interrupted_deletions(self) -> tuple[str, ...]:
        """按既有认领/隔离协议续清未完成删除，返回本次推进或消费的 ``operation_id``。

        结果与异常严格分为三类（互斥）：
        1. 活动会话占用（本线程、其它线程或其它进程持有非重入会话锁）：正常跳过该项，
           不抛错、不写事件、不改隔离目录/认领材料，返回元组不含该项；释放锁后再次调用
           可按原 ``operation_id`` 完成续清。
        2. 认领携带 ``store_read_error``/``ownership_error``，或隔离 ``manifest.json``
           摘要冲突、隔离续测库损坏/归属不明：抛含「人工核查」的 ``ValueError``
           （``RecoveryOperationError``），不执行清理与新增恢复事件，现场完整保留
           （既有 ``_record_unknown_recovery`` 标记 ``unknown`` 的路径除外）。
        3. 既有须抛错路径原样保留：清理 ``shutil.rmtree`` 的普通 ``OSError`` 不捕获、
           原样外抛且不写恢复结果事件；协议事件封套/路径冲突按既有路径抛
           ``RecoveryOperationError``。legacy ``deletions/*.json`` 认领同样按会话锁
           跳过或仅消费自身隔离项，不按旧 ``run_id`` 删除原目录。
        """

    def hold_storage_lock(
        self, run_id: str, *, operation: str = "storage", timeout: float | None = None
    ) -> AbstractContextManager[Any]:
        """取得既有短存储协调锁（``runs.lock`` 区域锁，非重入），用于管理写入协调。

        锁顺序固定为「会话锁/守卫 -> 短存储锁 -> SQLite 事务」：持会话锁/守卫期间可
        进入短存储锁；同一 ``run_id`` 短存储锁在同一执行上下文不可嵌套，已持有短存储
        锁时不得再反向获取会话锁或重复进入内部仓储的同 ``run_id`` 短存储锁。
        """

    def hold_session_guard(
        self, run_id: str, *, timeout: float = 0.0, operation: str = "management"
    ) -> AbstractContextManager[Any]:
        """非重入会话排他守卫（与管理写入协调用，区别于测量租约但互斥规则相同）。

        本线程（含已持测量租约或外层管理守卫）、其它线程或其它进程持有会话锁时，
        立即抛 ``RunRepositoryBusyError``（``ResumeSessionBusyError``），不借 TLS
        重入放行，``timeout`` 不用于等待本线程已有锁；退出只释放本层取得的句柄锁，
        不删除或清空 ``.lock`` 文件。
        """

    def is_session_active(self, run_id: str) -> bool:
        """非阻塞探测会话排他锁是否正被持有（含当前线程持有）。

        本线程、其它线程或其它进程持有会话锁/测量租约均返回 ``True``，锁完全未
        被持有时返回 ``False``；只读探测不创建锁文件/目录、不抢占所有权。
        """

    def publish_artifact(
        self,
        run_id: str,
        record: ArtifactRecord,
        staged_path: str,
        *,
        expected: ArtifactRecord,
        source: FileReference,
        operation: str,
        now: datetime | None = None,
    ) -> RunManifest:
        """在运行锁内复核产物操作身份，发布独占暂存文件并提交产物记录。

        ``record`` 是待登记的 completed 产物，``expected`` 是生成前实际读取的产物
        记录。提交时重新检查来源阶段仍完成且结果路径一致；同键记录已提交且摘要一致
        时幂等返回，不一致或状态已改变则拒绝覆盖。暂存文件必须位于 ``artifacts/``。
        文件先原子发布、manifest 后提交；manifest 提交失败时保留已发布文件并抛出
        ``commit_state='unknown'``，供下次按摘要重新核验，不伪装成完整成功。
        """

    def verify_file(self, run_id: str, reference: FileReference) -> Path:
        """校验登记文件仍位于运行目录内，且 SHA-256 和大小与引用一致。

        返回已校验文件的绝对路径；文件缺失或校验值不一致时直接失败，
        供后续阶段在消费前确认前置输入没有被替换。
        """

    def verify_artifact(self, run_id: str, artifact: ArtifactRecord) -> Path:
        """校验一条 ``completed`` 交付产物仍存在且与 manifest 登记值一致。

        交付产物是终态记录，归档服务在复用已完成产物前必须调用本方法：文件缺失、
        解析后越出 ``artifacts/``、大小或 SHA-256 不一致都要直接失败，避免把被删除或
        被替换的产物继续当作“已生成”。返回已校验文件的绝对路径。
        """

    def run_exists(self, run_id: str) -> bool:
        """判断指定运行目录是否完整存在并可用。"""

    def list_run_ids(self, *, include_invalid: bool = False) -> tuple[str, ...]:
        """列出运行根目录下的运行标识。"""


@runtime_checkable
class SessionOwnershipPort(Protocol):
    """会话排他所有权协调端口；由基础设施会话锁适配器实现。

    锁顺序约束：先取得非重入会话排他守卫，再在守卫内使用短存储锁；不得在持有短
    存储锁时阻塞等待会话锁。只读发现/浏览/加载不得调用本端口。
    测量会话租约（``ResumeSessionLease``）与管理守卫共用同一非重入排他域：
    本线程、其它线程或其它进程任一持锁时，守卫获取一律立即拒绝。
    """

    def hold_session_guard(
        self, run_id: str, *, timeout: float = 0.0, operation: str = "management"
    ) -> AbstractContextManager[Any]:
        """返回非重入会话排他守卫上下文；本线程或外部已持会话锁时立即拒绝。"""
        ...

    def is_session_active(self, run_id: str) -> bool:
        """非阻塞探测会话锁是否正被持有（含本线程持有返回 ``True``；不改状态）。"""
        ...


@runtime_checkable
class RunStorageLockPort(Protocol):
    """运行短存储锁协调端口；与既有 ``runs.lock`` 区域锁同一协议。"""

    def hold_storage_lock(
        self, run_id: str, *, operation: str = "storage", timeout: float | None = None
    ) -> AbstractContextManager[Any]:
        """返回短存储锁上下文，用于管理写入的检查与提交协调。"""
        ...


__all__ = [
    "ManifestMutation",
    "RecursiveManifestMutationError",
    "RunLayout",
    "RunManifestBaselineError",
    "RunManifestConflictError",
    "RunRepositoryBusyError",
    "RunRepositoryError",
    "RunRepositoryLockError",
    "RunRepositoryPort",
    "RunStorageLockPort",
    "SessionOwnershipPort",
]
