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
        """只删除目标 ``stage_task_id`` 的未完成阶段任务存档；取消零改动（唯一对外阶段删除入口）。

        路由与锁顺序固定为：非重入 ``hold_session_guard`` → 短存储锁
        ``_storage_context`` → 经 ``run_repository.layout(run_id).resume_store_path``
        （核路径仍位于目标 ``run_directory`` 内）与注入的 ``resume_store_factory``
        解析专用目标 store（缺依赖抛 ``delete_dependency_unavailable``，不回退
        ``self.store``/``store_for_run``）→ 经 ``run_repository.load_manifest`` 核
        manifest 归属与正式结果/输出/Artifact ``source_result`` 占用 → 调
        ``target_store.retire_unfinished_task`` 单事务完成 SQLite 守卫、删行与墓碑。

        必要条件为交付态 ``TaskDeliveryStatus.MEASURING``（非充分），且未测完
        （无持久测量完成事实、无最新 ``completed`` 尝试）、``publish_intents`` 为空、
        无活动会话与未核清 ``ACTIVE`` 尝试、manifest 无该阶段 COMPLETED/输出归属或
        引用其结果的产物登记；生命周期 ``STOPPED``/``INTERRUPTED``/
        ``PROTECTION_BLOCKED`` 在满足上述守卫时同样可删，不伪造 ``STOP``、不自行
        重整或关闭 ``ACTIVE``。同一事务写入持久 8 列墓碑（``original_created_at``、
        11 键 ``audit_digest``）与防复用约束，保留同容器兄弟阶段、manifest、正式结果
        及登记、校准、CSV、报告。活动会话（含同线程）、未核清 ``ACTIVE``、非
        ``MEASURING`` 交付、已测完、manifest 正式登记、墓碑/活动行冲突、归属不明、
        坏库或 schema 版本非当前（``schema_version_unsupported``）一律抛
        ``ResumeManagementError``（含非空 ``reason_code``）保留现场；已墓碑身份幂等
        重试成功返回且不重复产生副作用。整运行删除不进本端口。

        异常承诺边界（端口只经 ``ResumeManagementPort`` 可见异常）：
        - ``retire_unfinished_task`` 原语的拒绝、内部 SQLite ``OperationalError``/其它
          ``sqlite3.Error`` 失败（回滚后归一为 ``ResumeStoreError``）以及存档域损坏内容
          （``ResumeContractError``/``ValueError``/``TypeError``/``KeyError``，归一为
          ``ResumeStoreError``/``ResumeStoreCorruptionError``，``reason_code`` 如
          ``store_corrupt``）均由本方法捕获 ``ResumeStoreError`` 转为带非空
          ``reason_code`` 的 ``ResumeManagementError``（``from`` 保留原始原因链）；
          目标句柄关闭异常不会覆盖上述业务异常（用 ``add_note`` 附加诊断后原异常照常抛出）。
        - ``resume_store_factory`` 创建目标 store 抛 ``ResumeManagementError`` 时原样重抛；
          抛其它普通 ``Exception`` 时转为 ``ResumeManagementError``：类型名
          ``ResumeSchemaError`` → ``schema_version_unsupported``（固定为端口统一原因码，
          不泄露构造器内部细分码），``FileNotFoundError`` → ``stage_task_not_found``，
          其余异常自带非空 ``reason_code`` 时复用该码，否则 ``stage_store_unavailable``。
        - 请求类型不符抛 ``TypeError``、非法 ``stage_task_id`` 在进入锁前的格式解析抛
          ``ValueError``、活动会话占用（``hold_session_guard``）抛 ``RunRepositoryBusyError``/
          ``ResumeSessionBusyError`` 等既有约定异常原样保留，不被改写为删除业务拒绝；
          无业务异常传播时目标句柄 ``close()`` 的普通 ``Exception`` 失败被忽略，
          成功主结果仍返回 ``None``（不捕获 ``BaseException``）。
        """

    def restart_task(self, request: RestartResumeTaskRequest) -> ResumeTaskDetail:
        """在全新 ``run_id`` 容器创建同 ``stage`` 新阶段任务；原任务存档与进度不变。"""


__all__ = ["ResumeDiscoveryPort", "ResumeManagementPort"]
