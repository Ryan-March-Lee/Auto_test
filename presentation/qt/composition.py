"""Composition root for the Qt presentation process."""

from pathlib import Path
from typing import Any, Callable, Mapping

from application.archival_service import ResultArchivalService
from application.gui_data_service import GuiDataService
from application.run_history_service import RunHistoryService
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
    PathService,
)
from infrastructure.gui_data_service import (
    JsonConfigurationAdapter,
    ResultExportAdapter,
    ResultQueryAdapter,
)
from infrastructure.persistence.artifact_generator import ArchiveArtifactGenerator
from infrastructure.persistence.configuration_snapshot_repository import (
    FileConfigurationSnapshotRepository,
)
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
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.stage_artifact_repository import (
    FileStageArtifactRepository,
)
from infrastructure.persistence.stage_result_repository import FileStageResultRepository
from infrastructure.logging.app_logging import get_logger


_LOG = get_logger(__name__)


def _claimed_recovery_operation_ids(root: Path) -> tuple[str, ...]:
    identity = run_lock_identity(root, "recovery")
    return tuple(sorted(
        set(grouped_recovery_operations(identity))
        | {claim["operation_id"] for claim in legacy_recovery_claims(identity)}
    ))


def default_paths() -> PathService:
    """Qt 进程的默认路径服务。

    表现层其它模块只透传这个对象，不 import 基础设施；路径规则变化只影响本模块。
    """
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
    入口生成当前配置。表现层其它模块因此仍不需要 import 基础设施。
    """
    root = (paths or DEFAULT_PATHS).project_root

    def load_template() -> Mapping[str, Any]:
        return load_config_template(selected_config_template(root))

    return load_template


def build_gui_data_service(
    paths: PathService | None = None, *, config_path: Path | None = None,
    runs_root: Path | None = None, formal_export_paths: PathService | None = None,
) -> GuiDataService:
    paths = paths or DEFAULT_PATHS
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
    query = ResultQueryAdapter(
        paths,
        run_history=run_history,
        # 步骤 7 起阶段结果保存在独立阶段目录，运行目录只登记引用：浏览/导出按引用
        # 读取权威结果。这里注入的是阶段结果仓储的读取能力，不是运行写入路径。
        stage_results=FileStageResultRepository(paths=paths),
        # 步骤 20 起 CSV/报告与正式阶段结果同目录：报告定位复用阶段产物仓库的目录
        # 边界与身份派生规则，适配器不自行拼路径或退回运行目录。
        stage_artifacts=FileStageArtifactRepository(paths=paths),
    )
    # 历史管理的“重新生成失败产物”复用同一个归档服务与产物生成端口：产物写回原运行
    # 目录的受控路径，页面既不需要拼接路径，也不需要另写一份导出规则。
    archival = ResultArchivalService(
        runs=runs,
        generator=ArchiveArtifactGenerator(runs),
    )
    # 删除是独立的写入口：只读历史仓储不获得写权限，页面也不能直接删目录。
    deletion = FileRunDeletion(runs=runs)
    return GuiDataService(
        JsonConfigurationAdapter(config_path or paths),
        query,
        ResultExportAdapter(
            query, paths, formal_paths=formal_export_paths,
            protected_roots=(runs.root, default_runs_root(paths=formal_export_paths or paths)),
        ),
        run_history=RunHistoryService(
            statuses=run_history,
            archival=archival,
            # 同一运行目录仓储同时提供只读产物位置：数据可视化页的“打开测试报告”
            # 不自行拼路径。
            locations=run_history,
            # 用户明确发起的删除：整目录删除，进行中的运行由用例与适配器双重拒绝。
            deletions=deletion,
            # 按历史结果定位所属运行的归档报告：页面只拿状态与位置，不解析结果标识。
            results=query,
        ),
    )


def build_mock_data_paths(paths: PathService | None = None) -> MockDataPathService:
    """装配 Mock 场景与正式结果的只读路径服务。

    表现层只按正式测量类型要路径；``mock_data`` 目录边界、Windows 保留设备名与
    链接越界校验仍只在基础设施的路径服务里实现。
    """
    return MockDataPathService((paths or DEFAULT_PATHS).project_root)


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
