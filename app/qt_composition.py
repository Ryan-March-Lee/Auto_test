"""Application composition root for the Qt process.

Only startup entries may import this module. Presentation receives the resulting
narrow factories and services and never falls back to importing app or
infrastructure implementations.
"""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Any, Callable, Mapping

from app.gui_runtime import (
    GuiRunPreparation,
    ProductionResumeServices,
    connect_instruments,
    create_amplifier_measurement,
    create_cable_loss_measurement,
    create_driver_mapping_measurement,
    build_external_stage_result_adoption as build_stage_result_adoption,
)
from app.simulation_runtime import (
    DEFAULT_SIMULATION_TIME_SCALE,
    build_simulation_port,
    discard_simulated_run,
    prepare_simulated_run,
)
from application.archival_service import ResultArchivalService
from application.configuration_migration import (
    execute_named_snapshot_configuration_migration,
    execute_root_configuration_migration,
    preview_configuration_migration,
)
from application.device_registration import DeviceRegistrationService
from application.errors import ConfigurationError
from application.gui_data_service import GuiDataService
from application.ports.resume_store import ResumeStoreError
from application.resume.management_service import ResumeDiscoveryService
from application.run_history_service import RunHistoryService
from application.run_stage_adoption import ExternalStageResultAdoption
from domain.resume.models import parse_stage_task_id
from infrastructure.config.config_templates import (
    load_config_template,
    selected_config_template,
)
from infrastructure.discovery.instrument_discovery import (
    SCAN_MODE_SIMULATED,
    InstrumentDiscoveryError,
    build_scanner,
)
from infrastructure.discovery.simulated_network import demo_idn_responses
from infrastructure.filesystem.paths import (
    DEFAULT_PATHS,
    MOCK_CONFIG_FILENAME,
    MockDataPathService,
    PathScope,
    PathService,
    is_link_or_junction,
    same_absolute_path,
)
from infrastructure.gui_data_service import (
    JsonConfigurationAdapter,
    ResultExportAdapter,
    ResultQueryAdapter,
)
from infrastructure.logging.app_logging import get_logger
from infrastructure.persistence.artifact_generator import ArchiveArtifactGenerator
from infrastructure.persistence.configuration_snapshot_repository import (
    FileConfigurationSnapshotRepository,
)
from infrastructure.persistence.configuration_migration_log import (
    FileConfigurationMigrationAuditLog,
)
from infrastructure.persistence.device_registration import FileDeviceRegistration
from infrastructure.persistence.instrument_registry import InstrumentRegistry
from infrastructure.persistence.run_deletion import FileRunDeletion
from infrastructure.persistence.run_directory import default_runs_root
from infrastructure.persistence.run_history_repository import FileRunHistoryRepository
from infrastructure.persistence.run_coordinator import run_lock_identity
from infrastructure.persistence.run_recovery import (
    RecoveryOperationError,
    grouped_recovery_operations,
    legacy_recovery_claims,
)
from infrastructure.persistence.resume_session_lock import ResumeSessionOwnership
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
from infrastructure.persistence.stage_artifact_repository import (
    FileStageArtifactRepository,
)
from infrastructure.persistence.stage_result_repository import FileStageResultRepository
from presentation.qt.coordinator_factories import CoordinatorFactories
from presentation.qt.measurement_worker_factories import (
    build_measurement_worker_factories,
    build_resume_cable_loss_worker,
)


_LOG = get_logger(__name__)


def _claimed_recovery_operation_ids(root: Path) -> tuple[str, ...]:
    identity = run_lock_identity(root, "recovery")
    return tuple(sorted(
        set(grouped_recovery_operations(identity))
        | {claim["operation_id"] for claim in legacy_recovery_claims(identity)}
    ))


def default_paths() -> PathService:
    """Return the default path service for the Qt process."""
    return DEFAULT_PATHS


def build_configuration_snapshot_repository(
    paths: PathService | None = None,
) -> FileConfigurationSnapshotRepository:
    """装配用户快照仓储，并公开仓库内置的 Mock 配置模板。"""
    paths = paths or DEFAULT_PATHS
    return FileConfigurationSnapshotRepository(
        paths=paths,
        bundled_mock_config=paths.project_root / MOCK_CONFIG_FILENAME,
    )


def build_configuration_template_loader(
    paths: PathService | None = None,
) -> Callable[[], Mapping[str, Any]]:
    """装配“当前配置缺失时”使用的模板读取器。

    模板文件名由 ``AUTO_TEST_CONFIG_TEMPLATE`` 选择（默认 ``config.default.json``，
    离线演示可显式指向 ``config.mock.json``）；读取只在启动加载与
    ``launcher --validate-config`` 的回退路径发生，协调器负责经配置端口的唯一保存
    入口生成当前配置。
    """
    root = (paths or DEFAULT_PATHS).project_root

    def load_template() -> Mapping[str, Any]:
        return load_config_template(selected_config_template(root))

    return load_template


def build_configuration_migration_audit_log(
    paths: PathService | None = None,
) -> FileConfigurationMigrationAuditLog:
    """装配配置迁移审计适配器，路径固定为应用运行数据目录下的独立日志。"""
    service = paths or DEFAULT_PATHS
    return FileConfigurationMigrationAuditLog(
        service.test_results_dir / "configuration_migration_log.json"
    )


class _RunScopedReportDiscovery:
    """按 ``stage_task_id`` 的 ``run_id`` 路由到该运行库的单库只读发现服务。

    只读边界：
    - 每个运行库每次查询独立构造 ``SqliteResumeStore(..., read_only=True,
      create_schema=False)`` 并交给单库 ``ResumeDiscoveryService``，连接仅在查询期间以
      ``mode=ro`` + ``query_only=ON`` 短暂打开并在返回前关闭，不持有常驻句柄、不建表、
      不 checkpoint、不取会话锁、不触发归档或任何仪器动作；
    - 单库 ``ResumeDiscoveryService`` 原样透传 ``SqliteResumeStore`` 的 ``ResumeStoreError``，
      不重包装也不丢弃 ``reason_code``（避免多 store ``_store_for_task`` 循环后丢失
      ``stage_task_not_found`` 与 ``store_read_error`` 的区别）；绝不跨 ``run_id`` 串查其它库。
    """

    def __init__(self, runs: RunRepository, additional_runs: tuple[RunRepository, ...] = ()) -> None:
        self._runs = (runs, *additional_runs)

    def _repositories(self) -> tuple[RunRepository, ...]:
        return self._runs

    @staticmethod
    def _owns_run(runs: RunRepository, run_id: str) -> bool:
        try:
            layout = runs.layout(run_id)
        except (OSError, ValueError, TypeError):
            return False
        directory = Path(layout.run_directory)
        try:
            if is_link_or_junction(directory):
                return False
            return directory.exists()
        except OSError:
            return False

    def _runs_for_run(self, run_id: str) -> RunRepository:
        for runs in self._repositories():
            if self._owns_run(runs, run_id):
                return runs
        raise ValueError(f"运行不存在或越界: {run_id}")

    def _open_discovery(self, run_id: str, stage_task_id: str, operation: str) -> ResumeDiscoveryService:
        for runs in self._repositories():
            if not self._owns_run(runs, run_id):
                continue
            database_path = Path(runs.layout(run_id).resume_store_path)
            if not database_path.is_file():
                break
            store = SqliteResumeStore(
                database_path, read_only=True, create_schema=False
            )
            return ResumeDiscoveryService(store=store)
        raise ResumeStoreError(
            "续测 SQLite 库不存在",
            stage_task_id=stage_task_id,
            operation=operation,
            reason_code="store_not_found",
        )

    def list_incomplete_tasks(self):
        rows = []
        seen: set[str] = set()
        for runs in self._repositories():
            for run_id in runs.list_run_ids():
                if not self._owns_run(runs, run_id):
                    continue
                database_path = Path(runs.layout(run_id).resume_store_path)
                if not database_path.is_file():
                    continue
                store = SqliteResumeStore(
                    database_path, read_only=True, create_schema=False
                )
                for summary in ResumeDiscoveryService(store=store).list_incomplete_tasks():
                    if summary.stage_task_id not in seen:
                        seen.add(summary.stage_task_id)
                        rows.append(summary)
        rows.sort(key=lambda item: (item.created_at, item.stage_task_id))
        return tuple(rows)

    def load_task(self, stage_task_id: str):
        run_id, _stage = parse_stage_task_id(stage_task_id)
        return self._open_discovery(run_id, stage_task_id, "load_task").load_task(stage_task_id)

    def read_summary(self, stage_task_id: str):
        run_id, _stage = parse_stage_task_id(stage_task_id)
        return self._open_discovery(
            run_id, stage_task_id, "read_summary"
        ).read_summary(stage_task_id)


def build_report_discovery(
    runs: RunRepository,
    *,
    additional_runs: tuple[RunRepository, ...] = (),
) -> _RunScopedReportDiscovery:
    """为历史报告定位装配按运行路由的只读 ``ResumeDiscoveryPort`` 适配器。"""
    return _RunScopedReportDiscovery(runs, additional_runs=additional_runs)


class _CombinedRunHistoryRepository:
    """组合多个只读运行历史来源；按运行路由，同名运行优先主来源不跨根。"""

    def __init__(self, histories: tuple[Any, ...]) -> None:
        self._histories = tuple(history for history in histories if history is not None)

    def list_runs(self) -> tuple[Any, ...]:
        rows: list[Any] = []
        seen: set[str] = set()
        for history in self._histories:
            try:
                entries = history.list_runs()
            except (OSError, ValueError):
                continue
            for entry in entries:
                if entry.run_id in seen:
                    continue
                seen.add(entry.run_id)
                rows.append(entry)
        return tuple(rows)

    def list_run_summaries(self) -> tuple[Any, ...]:
        rows: list[Any] = []
        seen: set[str] = set()
        for history in self._histories:
            try:
                summaries = history.list_run_summaries()
            except (OSError, ValueError):
                continue
            for summary in summaries:
                run_id = getattr(summary, "run_id", "")
                if run_id in seen:
                    continue
                seen.add(run_id)
                rows.append(summary)
        return tuple(rows)

    @staticmethod
    def _owns_run(history: Any, run_id: str) -> bool:
        runs = getattr(history, "runs", None)
        if runs is None:
            return True
        try:
            layout = runs.layout(run_id)
        except (OSError, ValueError, TypeError):
            return False
        directory = Path(layout.run_directory)
        try:
            if is_link_or_junction(directory):
                return False
            return directory.exists()
        except OSError:
            return False

    def _history_for_run(self, run_id: str) -> Any:
        for history in self._histories:
            if not self._owns_run(history, run_id):
                continue
            try:
                history.list_results(run_id)
            except (OSError, ValueError):
                continue
            return history
        raise ValueError(f"运行不存在或无法读取: {run_id}")

    def _runs_for_run(self, run_id: str) -> Any:
        for history in self._histories:
            if not self._owns_run(history, run_id):
                continue
            runs = getattr(history, "runs", None)
            if runs is not None:
                return runs
        raise ValueError(f"运行不存在或无法读取: {run_id}")

    def layout(self, run_id: str) -> Any:
        return self._runs_for_run(run_id).layout(run_id)

    def load_manifest(self, run_id: str) -> Any:
        return self._runs_for_run(run_id).load_manifest(run_id)

    def read_run_json(self, run_id: str, relative_path: str, **kwargs: Any) -> Any:
        return self._runs_for_run(run_id).read_run_json(
            run_id, relative_path, **kwargs
        )

    def verify_artifact(self, run_id: str, artifact: Any) -> Any:
        return self._runs_for_run(run_id).verify_artifact(run_id, artifact)

    def list_results(self, run_id: str) -> tuple[Any, ...]:
        return self._history_for_run(run_id).list_results(run_id)

    def load(self, run_id: str, result_id: str) -> Any:
        return self._history_for_run(run_id).load(run_id, result_id)

    def read_bytes(self, run_id: str, result_id: str) -> bytes:
        return self._history_for_run(run_id).read_bytes(run_id, result_id)

    def artifact_location(
        self, run_id: str, kind: Any, *, source_result: str | None = None
    ) -> str | None:
        return self._history_for_run(run_id).artifact_location(
            run_id, kind, source_result=source_result
        )


class _RoutedRunDeletion:
    """按运行所属来源路由整运行删除，避免同名旧档误删主根中的运行。"""

    def __init__(self, runs: tuple[RunRepository, ...]) -> None:
        self._entries = tuple((repo, FileRunDeletion(runs=repo)) for repo in runs)

    def delete_run(self, run_id: str) -> None:
        for repo, deletion in self._entries:
            if _RunScopedReportDiscovery._owns_run(repo, run_id):
                return deletion.delete_run(run_id)
        return self._entries[0][1].delete_run(run_id)


class _RoutedArchivalService:
    """按运行所属来源路由归档/修复；未匹配时保持主来源既有错误。"""

    def __init__(
        self,
        primary: ResultArchivalService,
        additional: tuple[tuple[RunRepository, ResultArchivalService], ...],
    ) -> None:
        self._entries = ((primary.runs, primary), *additional)

    def _service_for(self, run_id: str) -> ResultArchivalService:
        for repo, service in self._entries:
            if _RunScopedReportDiscovery._owns_run(repo, run_id):
                return service
        return self._entries[0][1]

    def archive(self, request: Any, **kwargs: Any) -> Any:
        return self._service_for(request.run_id).archive(request, **kwargs)

    def repair_artifacts(self, run_id: str, **kwargs: Any) -> Any:
        return self._service_for(run_id).repair_artifacts(run_id, **kwargs)


def build_gui_data_service(
    paths: PathService | None = None, *, config_path: Path | None = None,
    runs_root: Path | None = None, formal_export_paths: PathService | None = None,
    mode: str = "formal",
    additional_result_scopes: tuple[Mapping[str, Any], ...] = (),
    additional_run_repositories: tuple[RunRepository, ...] = (),
) -> GuiDataService:
    paths = paths or DEFAULT_PATHS
    if mode in ("mock", "simulation_mock"):
        # Mock 数据服务在任何恢复写入/发现/查询之前锁定显式持久根并做物理隔离校验。
        paths = paths.require_isolated_simulation_resume()
        if runs_root is None:
            runs_root = paths.simulation_resume_runs_root
        else:
            paths.require_controlled_simulation_resume_runs_root(runs_root)
        validated_scopes: list[Mapping[str, Any]] = []
        legacy_runs_roots: list[Path] = []
        for scope in additional_result_scopes:
            scope_paths = scope.get("paths")
            if (
                not isinstance(scope_paths, PathService)
                or scope_paths.scope is not PathScope.SIMULATION
            ):
                raise ConfigurationError(
                    "Mock 数据服务的附加结果范围只能是显式旧临时仿真作用域"
                )
            legacy_scope = scope_paths.require_isolated_simulation_legacy()
            validated_scopes.append({**scope, "paths": legacy_scope})
            legacy_runs_roots.append(legacy_scope.simulation_runs_root)
        additional_result_scopes = tuple(validated_scopes)
        for repository in additional_run_repositories:
            repository_root = getattr(repository, "root", None)
            if repository_root is None or not any(
                same_absolute_path(repository_root, root)
                for root in legacy_runs_roots
            ):
                raise ConfigurationError(
                    "Mock 数据服务的附加运行仓储必须绑定显式旧临时仿真运行根"
                )
    # 历史查看/导出只注入运行目录历史：旧全局兼容副本已退役，正式测量结果仓储
    # 不进入 GUI 数据服务，从依赖关系上保证历史数据不会成为新运行的输入。
    runs = RunRepository(root=runs_root, paths=paths)
    # 只续清上次进程已认领的隔离项。任何失败都保留现场并降级为启动日志，
    # 不阻止 GUI 打开配置编辑器；损坏/未知记录由操作日志要求人工核查。
    try:
        recovered_operation_ids = runs.recover_interrupted_deletions()
        if recovered_operation_ids:
            _LOG.info(
                "启动续清已认领隔离项: operation_id=%s",
                ", ".join(recovered_operation_ids),
            )
    except Exception as recovery_error:
        failed_operation_id = (
            recovery_error.operation_id
            if isinstance(recovery_error, RecoveryOperationError) else None
        )
        try:
            operation_ids = _claimed_recovery_operation_ids(runs.root)
        except (OSError, ValueError, TypeError, KeyError) as discovery_error:
            operation_ids = ()
            _LOG.warning("启动恢复失败后认领发现也失败，需人工核查: %s", discovery_error)
        if failed_operation_id:
            operation_ids = (failed_operation_id,)
        _LOG.exception(
            "启动续清已认领隔离项失败，operation_id=%s；保留现场并需人工核查: %s",
            ", ".join(operation_ids) or "无法发现", recovery_error,
        )
    run_history = FileRunHistoryRepository(runs=runs)
    additional_histories: list[Any] = []
    for scope in additional_result_scopes:
        scope_history = scope.get("run_history")
        if scope_history is not None:
            additional_histories.append(scope_history)
    combined_history = (
        _CombinedRunHistoryRepository((run_history, *additional_histories))
        if additional_histories
        else run_history
    )
    query = ResultQueryAdapter(
        paths,
        run_history=run_history,
        # 步骤 7 起阶段结果保存在独立阶段目录，运行目录只登记引用：浏览/导出按引用
        # 读取权威结果。这里注入的是阶段结果仓储的读取能力，不是运行写入路径。
        stage_results=FileStageResultRepository(paths=paths),
        # 步骤 20 起 CSV/报告与正式阶段结果同目录：报告定位复用阶段产物仓库的目录
        # 边界与身份派生规则，适配器不自行拼路径或退回运行目录。
        stage_artifacts=FileStageArtifactRepository(paths=paths),
        additional_scopes=additional_result_scopes,
    )
    # 历史管理的“重新生成失败产物”复用同一个归档服务与产物生成端口：产物写回原运行
    # 目录的受控路径，页面既不需要拼接路径，也不需要另写一份导出规则。
    archival = ResultArchivalService(
        runs=runs,
        generator=ArchiveArtifactGenerator(runs),
    )
    if additional_run_repositories:
        additional_archivals: list[tuple[RunRepository, ResultArchivalService]] = []
        for repo in additional_run_repositories:
            scope_paths = None
            for scope in additional_result_scopes:
                scope_history = scope.get("run_history")
                if getattr(scope_history, "runs", None) is repo:
                    scope_paths = scope.get("paths")
                    break
            legacy_stage_results = (
                FileStageResultRepository(paths=scope_paths)
                if isinstance(scope_paths, PathService)
                else None
            )
            additional_archivals.append(
                (
                    repo,
                    ResultArchivalService(
                        runs=repo,
                        generator=ArchiveArtifactGenerator(repo),
                        stage_results=legacy_stage_results,
                    ),
                )
            )
        archival = _RoutedArchivalService(archival, tuple(additional_archivals))
    # 删除是独立的写入口：只读历史仓储不获得写权限，页面也不能直接删目录。
    deletion: Any = FileRunDeletion(runs=runs)
    if additional_run_repositories:
        deletion = _RoutedRunDeletion((runs, *additional_run_repositories))
    history_service = RunHistoryService(
        statuses=combined_history,
        archival=archival,
        # 同一运行目录仓储同时提供只读产物位置：数据可视化页的“打开测试报告”
        # 不自行拼路径。
        locations=combined_history,
        # 用户明确发起的删除：整目录删除，进行中的运行由用例与适配器双重拒绝。
        deletions=deletion,
        # 按历史结果定位所属运行的归档报告：页面只拿状态与位置，不解析结果标识。
        results=query,
        # S5.1：历史整运行删除在组合根层显式注入会话所有权（与生产测量同 root），
        # 保证同线程/跨线程/跨进程活动会话预检与底层 discard_run 会话守卫双保险。
        session_ownership=ResumeSessionOwnership(runs.root),
    )
    # S4.3 报告归属只读发现端口：保持 RunHistoryService.__init__ 冻结签名不变，在组合根
    # 经现有受控属性注入按 run_id 路由的只读 ResumeDiscoveryService（mode=ro，不取锁）。
    history_service._report_discovery = build_report_discovery(
        runs, additional_runs=additional_run_repositories
    )
    formal_paths = formal_export_paths or paths
    gui_data_service = GuiDataService(
        JsonConfigurationAdapter(config_path or formal_paths),
        query,
        ResultExportAdapter(
            query, paths, formal_paths=formal_paths,
            protected_roots=(
                runs.root,
                default_runs_root(paths=formal_paths),
                *(Path(repo.root) for repo in additional_run_repositories),
            ),
        ),
        run_history=history_service,
    )
    # S5.1：在生产数据服务实例上挂载幂等续测端口安装器。协调器由默认 composition
    # 构造（measurement_workers）与 QML Workspace（Wiring）都会调用它，确保无论
    # 哪条路径创建 coordinator 都能在同一 root 的 ownership/只读发现/管理/安全门下工作。
    resolve_mode = "mock" if mode in ("mock", "simulation_mock") else "formal"
    if resolve_mode == "mock":
        resume_services = ProductionResumeServices(
            runs_root=Path(runs.root),
            run_repository=runs,
            ownership=history_service.session_ownership,
            paths=paths,
            simulation_resume_paths=paths.simulation_resume_paths,
            ledger_sink=None,
            mode="mock",
        )
    else:
        resume_services = ProductionResumeServices(
            runs_root=Path(runs.root),
            run_repository=runs,
            ownership=history_service.session_ownership,
            paths=paths,
            simulation_paths=paths.simulation_paths,
            simulation_resume_paths=paths.simulation_resume_paths,
            ledger_sink=None,
            mode="formal",
        )

    def resume_ports_installer(coordinator: Any) -> ProductionResumeServices:
        return resume_services.install_on_coordinator(coordinator)

    gui_data_service.resume_ports_installer = resume_ports_installer
    gui_data_service.resume_services = resume_services
    # S5.1 启动协调恢复入口：在组合根启动恢复段（与上方 runs.recover_interrupted_deletions 同一阶段）
    # 对发布/对账窗口任务做只读预筛 + 会话租约内 S4.1 恢复；只读浏览/列表/加载本身仍绝不触发写。
    startup_report = resume_services.run_startup_coordination_safely()
    gui_data_service.resume_startup_report = startup_report
    return gui_data_service


def build_stage_result_adoption_factory() -> Callable[[PathService], ExternalStageResultAdoption]:
    """按每次采用的当前结果作用域创建端口，保留仿真目录隔离。"""
    def build(paths: PathService) -> ExternalStageResultAdoption:
        return build_stage_result_adoption(paths)

    return build


def build_mock_data_paths(paths: PathService | None = None) -> MockDataPathService:
    """装配 Mock 场景与正式结果的只读路径服务。"""
    return MockDataPathService((paths or DEFAULT_PATHS).project_root)


def build_device_registration_service(
    paths: PathService | None = None,
) -> DeviceRegistrationService:
    return DeviceRegistrationService(FileDeviceRegistration(paths or DEFAULT_PATHS))


def build_device_scanner_factory(
    paths: PathService | None = None,
) -> Any:
    """返回 ``mode -> InstrumentScanner`` 工厂，供配置页的设备发现面板使用。

    每次扫描都重新读取设备表：手工新增或退役的设备在下一轮扫描即可被识别，不需要
    重启程序。设备表损坏时抛出 :class:`InstrumentDiscoveryError`，由面板把失败原
    因显示给用户，而不是退回空设备表把全部设备显示成“未知设备”。
    """

    def factory(mode: str):
        registry_path = (paths or DEFAULT_PATHS).instruments_file
        try:
            registry = InstrumentRegistry.load(registry_path)
        except (OSError, ValueError) as error:
            raise InstrumentDiscoveryError(
                f"无法读取设备表 {registry_path}: {error}"
            ) from error
        # 离线演示展示设备表里登记的全部仪器：把设备表交给演示响应生成器，按各自的
        # 当前 IP、探测端口与身份补出 *IDN?，不另存一份会与设备表脱节的设备清单。
        responses = (
            demo_idn_responses(registry) if mode == SCAN_MODE_SIMULATED else None
        )
        return build_scanner(registry=registry, mode=mode, responses=responses)

    return factory


class GuiSimulationLifecycle:
    """Adapter pair matching the application simulation lifecycle ports."""

    def __init__(self, *, time_scale: float = DEFAULT_SIMULATION_TIME_SCALE) -> None:
        self._time_scale = time_scale

    def prepare(self, candidate, match, *, mock_paths, paths, now=None):
        return prepare_simulated_run(
            candidate,
            match,
            mock_paths=mock_paths,
            paths=paths,
            time_scale=self._time_scale,
            now=now,
        )

    def discard(self, assembly):
        return discard_simulated_run(assembly)


def build_runtime_factories(
    paths: PathService | None = None,
    *,
    simulation_time_scale: float = DEFAULT_SIMULATION_TIME_SCALE,
) -> CoordinatorFactories:
    """Create all application-side factories required by the Qt coordinator."""
    simulation = GuiSimulationLifecycle(time_scale=simulation_time_scale)
    service = paths or DEFAULT_PATHS
    # 正式测量与窗口历史共用同一数据根；仿真 worker 会按当前上下文覆盖 paths。
    # S5.1：三类生产测量工厂显式开启阶段任务存档（{run_id}:{stage} 独立行、冻结配置/校准
    # 正文、S2.1 逐点提交、S3.1 生命周期、S4.2 唯一权威发布）；默认工厂函数自身保持
    # enable_resume_archive=False 以兼容直接调用方。
    measurements = {
        "create_cable_loss_measurement": partial(
            create_cable_loss_measurement, paths=service, enable_resume_archive=True
        ),
        "create_driver_mapping_measurement": partial(
            create_driver_mapping_measurement, paths=service, enable_resume_archive=True
        ),
        "create_amplifier_measurement": partial(
            create_amplifier_measurement, paths=service, enable_resume_archive=True
        ),
    }
    build_workers = partial(
        build_measurement_worker_factories,
        measurement_factories=measurements,
    )

    def measurement_workers(*args: Any, **kwargs: Any) -> Any:
        # ApplicationCoordinator 在 __init__ 内以 simulated_context_provider=
        # self.current_simulated_run 调用本工厂：借 bound method.__self__ 在创建
        # MeasurementController / Workspace 之前把同一生产续测端口安装到 coordinator。
        provider = kwargs.get("simulated_context_provider")
        if provider is None and args:
            provider = args[0]
        coordinator = getattr(provider, "__self__", None)
        if coordinator is not None:
            installer = getattr(
                getattr(coordinator, "gui_data_service", None),
                "resume_ports_installer",
                None,
            )
            if callable(installer):
                installer(coordinator)
        return build_workers(*args, **kwargs)

    return CoordinatorFactories(
        run_preparation=GuiRunPreparation(paths=service),
        simulation_preparation=simulation,
        simulation_discard=simulation,
        simulation_port=build_simulation_port,
        measurement_workers=measurement_workers,
        resume_workers=build_resume_cable_loss_worker,
    )


def build_coordinator_factory_kwargs(
    paths: PathService | None = None,
    *,
    instrument_worker_type=None,
    instrument_recovery_worker_type=None,
) -> dict[str, Any]:
    """Return the complete explicit factory kwargs for a Qt coordinator."""
    factories = build_runtime_factories(paths)
    instrument, recovery = build_instrument_worker_factories(
        connect_instruments,
        instrument_worker_type=instrument_worker_type,
        instrument_recovery_worker_type=instrument_recovery_worker_type,
    )
    return {
        "factories": factories,
        "instrument_worker_factory": instrument,
        "instrument_recovery_worker_factory": recovery,
    }


def build_instrument_worker_factories(
    connect_factory,
    *,
    instrument_worker_type=None,
    instrument_recovery_worker_type=None,
) -> tuple[Any, Any]:
    """Bind hardware connection to the two connection worker constructors."""
    from presentation.qt.workers import InstrumentRecoveryWorker, InstrumentWorker

    return (
        partial(
            instrument_worker_type or InstrumentWorker, connect_factory=connect_factory
        ),
        partial(
            instrument_recovery_worker_type or InstrumentRecoveryWorker,
            connect_factory=connect_factory,
        ),
    )


def build_coordinator_kwargs(
    paths: PathService | None = None,
    *,
    config_path: Path | None = None,
    include_device_registration: bool = False,
) -> dict[str, Any]:
    """Assemble every explicit dependency consumed by a Qt startup entry.

    Construction follows the former window-entry order: runtime factories,
    snapshots, stage-result adoption, mock paths, GUI data service, then the
    deferred template loader. The coordinator still creates its controller.
    """
    paths = paths or default_paths()
    kwargs = build_coordinator_factory_kwargs(paths)
    if include_device_registration:
        kwargs["device_registration"] = build_device_registration_service(paths)
    snapshots = build_configuration_snapshot_repository(paths)
    gui_data_service = build_gui_data_service(paths, config_path=config_path)
    migration_audit_log = build_configuration_migration_audit_log(paths)
    kwargs.update({
        "paths": paths,
        "config_path": config_path,
        "configuration_snapshots": snapshots,
        "stage_result_adoption_factory": build_stage_result_adoption_factory(),
        "mock_paths": build_mock_data_paths(paths),
        "gui_data_service": gui_data_service,
        "configuration_template": build_configuration_template_loader(paths),
        "configuration_migration_preview": preview_configuration_migration,
        "configuration_migration_execute_root": partial(
            execute_root_configuration_migration,
            configuration_port=gui_data_service.configuration,
            audit_port=migration_audit_log,
        ),
        "configuration_migration_execute_snapshot": partial(
            execute_named_snapshot_configuration_migration,
            snapshot_repository=snapshots,
            audit_port=migration_audit_log,
        ),
    })
    return kwargs


def build_simulation_history_service_factory(paths: PathService) -> Callable[[], GuiDataService]:
    """Bind the isolated history service used after entering a simulated run.

    新 Mock 结果与续测任务绑定持久根；旧 ``temp/simulation_runs`` 只作为只读兼容
    浏览来源注入，不进入新增续测发现或领取。
    """
    def build() -> GuiDataService:
        resume_paths = paths.require_isolated_simulation_resume()
        legacy_paths = paths.require_isolated_simulation_legacy()
        legacy_repository = RunRepository(root=legacy_paths.simulation_runs_root)
        legacy_scope = {
            "paths": legacy_paths,
            "run_history": FileRunHistoryRepository(runs=legacy_repository),
            "stage_results": FileStageResultRepository(paths=legacy_paths),
            "stage_artifacts": FileStageArtifactRepository(paths=legacy_paths),
        }
        return build_gui_data_service(
            resume_paths,
            runs_root=resume_paths.simulation_resume_runs_root,
            formal_export_paths=paths,
            mode="mock",
            additional_result_scopes=(legacy_scope,),
            additional_run_repositories=(legacy_repository,),
        )

    return build


__all__ = [
    "GuiSimulationLifecycle",
    "build_coordinator_factory_kwargs",
    "build_coordinator_kwargs",
    "build_configuration_snapshot_repository",
    "build_configuration_migration_audit_log",
    "build_configuration_template_loader",
    "build_device_scanner_factory",
    "build_device_registration_service",
    "build_gui_data_service",
    "build_instrument_worker_factories",
    "build_mock_data_paths",
    "build_runtime_factories",
    "build_simulation_history_service_factory",
    "build_stage_result_adoption",
    "build_stage_result_adoption_factory",
    "default_paths",
]
