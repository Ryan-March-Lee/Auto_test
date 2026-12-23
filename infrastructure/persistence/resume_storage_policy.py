"""续测 SQLite 生产日志/同步/提交节奏策略（S1.3 首次创建）。

本模块只声明"生产上采用哪一个 SQLite 日志+同步模式"以及与之绑定的忙等待参数，
不执行任何测量、不读写续测库。策略必须由 S1.3 的固定磁盘/仿真探针
``tools/resume_storage_probe.py`` 在代表性载荷、后台只读、锁争用、写入失败与进程
终止探针下实测后被选为"生产策略"；本模块不自行推断、不改用 JSON 或批量提交降级。

候选模式只允许两种（见计划 S1.3）：

- ``WAL+FULL``：``PRAGMA journal_mode=WAL`` / ``PRAGMA synchronous=FULL``；
- ``DELETE+FULL``：``PRAGMA journal_mode=DELETE`` / ``PRAGMA synchronous=FULL``。

候选按当前 Spec 的事务完整性、恢复、只读、锁争用和停止安全门禁选定；逐点提交延迟
仅作为观测，不参与首版候选通过判定。若没有候选满足这些不变量，本模块保留清晰的
失败状态（``SELECTED_STORAGE_PROFILE is None``），``require_storage_profile`` 抛错，
调用方不得据此做生产发布结论，也不得降级为 JSON 或批量提交。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Union

PathLike = Union[str, "Path"]

#: 允许的候选日志/同步模式；顺序即探针默认的候选顺序（先到先得选第一个全通过者）。
ALLOWED_CANDIDATE_MODES: tuple[str, ...] = ("WAL+FULL", "DELETE+FULL")

#: S1.3 预算矩阵统一忙等待上限（探针阈值与生产策略共用）。
BUSY_TIMEOUT_MS = 250

_MODE_TO_JOURNAL: dict[str, tuple[str, str]] = {
    "WAL+FULL": ("WAL", "FULL"),
    "DELETE+FULL": ("DELETE", "FULL"),
}


class ResumeStoragePolicyError(RuntimeError):
    """存储策略缺失、非法或在无候选通过时被要求用于生产发布。"""


@dataclass(frozen=True)
class SqliteStorageProfile:
    """被选定用于生产的 SQLite 存储配置（日志模式 + 同步级别 + 忙等待）。"""

    candidate_id: str
    mode: str
    journal_mode: str
    synchronous: str
    busy_timeout_ms: int

    def __post_init__(self) -> None:
        if not isinstance(self.candidate_id, str) or not self.candidate_id.strip():
            raise ResumeStoragePolicyError("candidate_id 必须是非空字符串")
        if self.mode not in _MODE_TO_JOURNAL:
            raise ResumeStoragePolicyError(
                f"候选模式必须是 {ALLOWED_CANDIDATE_MODES} 之一，收到 {self.mode!r}"
            )
        expected_journal, expected_sync = _MODE_TO_JOURNAL[self.mode]
        if self.journal_mode.upper() != expected_journal:
            raise ResumeStoragePolicyError(
                f"{self.mode} 必须对应 journal_mode={expected_journal}"
            )
        if self.synchronous.upper() != expected_sync:
            raise ResumeStoragePolicyError(
                f"{self.mode} 必须对应 synchronous={expected_sync}"
            )
        if (
            isinstance(self.busy_timeout_ms, bool)
            or not isinstance(self.busy_timeout_ms, int)
            or self.busy_timeout_ms != BUSY_TIMEOUT_MS
        ):
            raise ResumeStoragePolicyError(
                f"busy_timeout_ms 必须固定为 {BUSY_TIMEOUT_MS}"
            )


def build_profile(candidate_id: str, mode: str) -> SqliteStorageProfile:
    """按候选身份与模式构造规范存储配置（其它字段由模式固定推导）。"""
    if mode not in _MODE_TO_JOURNAL:
        raise ResumeStoragePolicyError(
            f"候选模式必须是 {ALLOWED_CANDIDATE_MODES} 之一，收到 {mode!r}"
        )
    journal, sync = _MODE_TO_JOURNAL[mode]
    return SqliteStorageProfile(
        candidate_id=candidate_id,
        mode=mode,
        journal_mode=journal,
        synchronous=sync,
        busy_timeout_ms=BUSY_TIMEOUT_MS,
    )


# ---------------------------------------------------------------------------
# 由证据选定的生产策略
# ---------------------------------------------------------------------------
#
# 状态：**WAL+FULL 已按修订后门禁选定（selected）**。
#
# S1.3 正式矩阵（6 个代表配置 × 每候选 3 轮 × 每轮 800 次有效点事务）保留完整
# 延迟样本和摘要，但当前 Spec 已移除逐点提交延迟/忙等待百分位的固定验收门槛。
# WAL+FULL 的其它门禁通过；DELETE+FULL 的后台只读存在错误，因此按候选顺序选定 WAL+FULL。
# 停止到清理启动、恢复、checkpoint、序号/摘要和 FULL 同步模式门禁仍须通过。
#
# 依据修订后的 Spec，仍保持 WAL+FULL、FULL 同步、逐点事务和固定 busy timeout；
# 不因性能观测不达标而切换到 NORMAL、JSON 或批量提交。
SELECTION_STATUS = "selected"
SELECTED_CANDIDATE_ID: str | None = "wal_full"
SELECTED_STORAGE_PROFILE: SqliteStorageProfile | None = build_profile("wal_full", "WAL+FULL")

#: 产生上述结论的完整矩阵说明证据目录（步骤记录登记；正式验证须在 verification 目录独立复跑）。
SELECTION_EVIDENCE_DIR = (
    "artifacts/resume-plan/S1.3/verification/probe-20261223T130316Z/"
    "assert-budget-revised-20261224T020000Z"
)
SELECTION_EVIDENCE_SUMMARY = (
    "selected_candidate=wal_full, overall_budget_pass=true under the revised Spec; "
    "WAL+FULL passes all non-performance gates, while DELETE+FULL has background reader errors"
)

#: 选择所依据的探针命令（与证据目录由步骤记录登记，本模块只记录可复跑入口）。
SELECTION_EVIDENCE_COMMAND = (
    "tools/resume_storage_probe.py --output artifacts/resume-plan/S1.3/verification/<唯一目录>"
)


def selection_is_pending() -> bool:
    """生产策略是否仍未定案（尚未取得完整探针证据）。"""
    return SELECTED_STORAGE_PROFILE is None and SELECTION_STATUS == "pending_probe_evidence"


def require_storage_profile() -> SqliteStorageProfile:
    """返回生产存储配置；未定案或无候选通过时拒绝并保留清晰失败状态。"""
    if SELECTED_STORAGE_PROFILE is None:
        if selection_is_pending():
            raise ResumeStoragePolicyError(
                "S1.3 生产存储策略尚未定案：等待完整 36 轮探针证据与 --assert-budget "
                "判定，未产出前拒绝生产构造与发布结论"
            )
        raise ResumeStoragePolicyError(
            "S1.3 探针没有候选按预算通过全部代表配置；保留失败状态，"
            "不得依此做生产发布结论，也不得降级为 JSON 或批量提交"
        )
    return SELECTED_STORAGE_PROFILE


def build_store(
    database_path: PathLike,
    *,
    read_only: bool = False,
    create_schema: bool = True,
    clock=None,
):
    """按选定生产策略构造 ``SqliteResumeStore``（延迟导入避免循环依赖）。"""
    from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

    profile = require_storage_profile()
    return SqliteResumeStore(
        database_path,
        read_only=read_only,
        create_schema=create_schema,
        journal_mode=profile.journal_mode,
        synchronous=profile.synchronous,
        busy_timeout_ms=profile.busy_timeout_ms,
        clock=clock,
    )


__all__ = [
    "ALLOWED_CANDIDATE_MODES",
    "BUSY_TIMEOUT_MS",
    "ResumeStoragePolicyError",
    "SELECTED_CANDIDATE_ID",
    "SELECTED_STORAGE_PROFILE",
    "SELECTION_EVIDENCE_COMMAND",
    "SELECTION_EVIDENCE_DIR",
    "SELECTION_EVIDENCE_SUMMARY",
    "SELECTION_STATUS",
    "SqliteStorageProfile",
    "build_profile",
    "build_store",
    "require_storage_profile",
    "selection_is_pending",
]
