"""PA 自动测试系统启动器。"""

import os
import sys
import argparse
import importlib
import importlib.util
import traceback
from pathlib import Path
from typing import Dict

from domain.configuration.types import ConfigValidationResult
from infrastructure.config.config_templates import selected_config_template
from infrastructure.config.validation import validate_config_file
from infrastructure.logging.app_logging import setup_logging
from infrastructure.runtime import (
    DEPENDENCY_LOCK_FILE,
    interpreter_command,
    python_version_requirement,
    python_version_supported,
    validate_python_interpreter,
    verification_commands,
)
from infrastructure.runtime.dependency_lock import (
    DependencyLockError,
    LockDrift,
    installed_packages,
    lock_drift,
    read_lock_packages,
)


PROJECT_ROOT = Path(__file__).resolve().parent
EXIT_SUCCESS = 0
EXIT_CONFIG_ERROR = 2
EXIT_CONFIG_FILE_ERROR = 3
EXIT_ENVIRONMENT_ERROR = 4
EXIT_DEPENDENCY_ERROR = 5
EXIT_GUI_ERROR = 6
EXIT_RUN_NOT_FOUND = 7
EXIT_RUN_NOT_RESUMABLE = 8
EXIT_RUN_INTEGRITY_ERROR = 9
EXIT_RUN_INVALID = 10
EXIT_INTERRUPTED = 130
EXPECTED_CONDA_ENV = "Auto_test"


def inspect_run(run_id: str, *, resume: bool = False, verify: bool = False, runs_root=None) -> int:
    """离线读取或校验运行状态；不修改运行目录、不启动测量。"""
    from application.run_service import inspect_run as inspect_run_service
    from infrastructure.persistence.run_repository import RunRepository

    repository = RunRepository(root=runs_root) if runs_root is not None else RunRepository()
    result = None
    try:
        if resume or verify:
            result = inspect_run_service(repository, run_id, verify_files=verify)
            manifest = result.manifest
        else:
            manifest = repository.load_manifest(run_id)
    except FileNotFoundError as error:
        print(f"运行不存在: {error}", file=sys.stderr)
        return EXIT_RUN_NOT_FOUND
    except ValueError as error:
        print(f"运行无效: {error}", file=sys.stderr)
        return EXIT_RUN_INVALID

    if result is not None and resume and not result.resumable:
        print(f"运行 {run_id} 不可恢复: {result.reason}", file=sys.stderr)
        return (
            EXIT_RUN_INTEGRITY_ERROR
            if result.failure_kind == "integrity"
            else EXIT_RUN_NOT_RESUMABLE
        )
    print(f"运行: {manifest.run_id}")
    print(f"状态: {manifest.status.value}")
    print(f"创建时间: {manifest.created_at}")
    if manifest.updated_at:
        print(f"更新时间: {manifest.updated_at}")
    if manifest.error:
        print(f"运行错误: {manifest.error}")
    for name, stage in manifest.stages.items():
        print(f"阶段 {name}: {stage.status.value}")
        if stage.error:
            print(f"  错误: {stage.error}")
        if stage.result:
            print(f"  结果: {stage.result}")
    if result is None:
        references = (*manifest.inputs, *manifest.outputs)
        if manifest.config is not None:
            references = (manifest.config, *references)
        if references:
            print("登记文件:")
            for reference in references:
                print(f"  {reference.path}")
        return EXIT_SUCCESS
    if result.files:
        print("文件校验:")
        for check in result.files:
            suffix = "通过" if check.valid else f"失败: {check.error}"
            print(f"  {check.path}: {suffix}")
    if resume:
        print(f"运行 {run_id} 离线恢复检查通过；尚未启动测量。")
    elif verify and not result.resumable:
        print(f"完整性/可恢复性检查失败: {result.reason}", file=sys.stderr)
        return (
            EXIT_RUN_NOT_RESUMABLE
            if result.failure_kind == "not_resumable"
            else EXIT_RUN_INTEGRITY_ERROR
        )
    return EXIT_SUCCESS


def list_runs(*, runs_root=None) -> int:
    """离线列出运行及其状态。"""
    from infrastructure.persistence.run_repository import RunRepository

    repository = RunRepository(root=runs_root) if runs_root is not None else RunRepository()
    for run_id in repository.list_run_ids(include_invalid=True):
        try:
            manifest = repository.load_manifest(run_id)
            print(f"{run_id}\t{manifest.status.value}")
        except Exception as error:
            print(f"{run_id}\t无效: {error}")
    return EXIT_SUCCESS


def _pending_recovery_operations(identity) -> list[dict]:
    """只读汇总未收敛的已认领隔离项；结构冲突拒绝解释为成功。"""
    from infrastructure.persistence.run_recovery import (
        legacy_recovery_claims,
        pending_recovery_operations,
    )

    return pending_recovery_operations(identity) + legacy_recovery_claims(identity)


def list_pending_recovery(*, runs_root=None) -> int:
    """只读列出待续清认领，不创建锁文件、事件或修改隔离目录。"""
    from application.ports.run_repository import RunRepositoryError
    from infrastructure.persistence.run_coordinator import run_lock_identity
    from infrastructure.persistence.run_repository import RunRepository

    repository = RunRepository(root=runs_root) if runs_root is not None else RunRepository()
    try:
        identity = run_lock_identity(repository.root, "recovery")
        pending = _pending_recovery_operations(identity)
    except (OSError, ValueError, TypeError, KeyError, RunRepositoryError) as error:
        print(f"待恢复项无法完整发现，需人工核查: {error}", file=sys.stderr)
        return EXIT_RUN_INTEGRITY_ERROR
    if not pending:
        print("没有待恢复的已认领隔离项。")
        return EXIT_SUCCESS
    print(f"待恢复已认领隔离项: {len(pending)}")
    for item in pending:
        print(
            f"{item['operation_id']}\t{item['event']}\t{item['run_id']}\t{item['state']}\t"
            + ";".join(item["locations"])
        )
    return EXIT_SUCCESS


def recover_pending(*, runs_root=None) -> int:
    """显式续清既有认领；不创建新认领，也不按 run_id 删除运行目录。"""
    from application.ports.run_repository import RunRepositoryError
    from infrastructure.persistence.run_coordinator import run_lock_identity
    from infrastructure.persistence.run_recovery import RecoveryOperationError
    from infrastructure.persistence.run_repository import RunRepository

    repository = RunRepository(root=runs_root) if runs_root is not None else RunRepository()
    operation_ids: tuple[str, ...] = ()
    try:
        identity = run_lock_identity(repository.root, "recovery")
        # 先完成全量只读预检，避免已知坏记录被部分恢复掩盖。
        pending = _pending_recovery_operations(identity)
        operation_ids = tuple(item["operation_id"] for item in pending)
        recovered_operation_ids = repository.recover_interrupted_deletions()
    except (OSError, ValueError, TypeError, KeyError, RunRepositoryError) as error:
        if isinstance(error, RecoveryOperationError):
            operation_ids = (error.operation_id,)
        print(
            f"待恢复项续清失败，operation_id={', '.join(operation_ids) or '无法发现'}；"
            f"需人工核查: {error}",
            file=sys.stderr,
        )
        return EXIT_RUN_INTEGRITY_ERROR
    if recovered_operation_ids:
        print("已续清 operation_id: " + ", ".join(recovered_operation_ids))
    else:
        print("没有需要续清的已认领隔离项。")
    return EXIT_SUCCESS


def _terminal_recorder(run_id: str, *, runs_root=None) -> "RunStageRecorder":
    """装配纯记账恢复器；与 GUI 一样注入 FileTerminalAccounting，不创建测量端口。"""
    from application.run_stages import RunStageRecorder
    from infrastructure.persistence.run_repository import RunRepository
    from infrastructure.persistence.terminal_accounting import FileTerminalAccounting

    repository = RunRepository(root=runs_root) if runs_root is not None else RunRepository()
    return RunStageRecorder(
        repository,
        run_id,
        accounting=FileTerminalAccounting(repository.root),
    )


def list_pending_terminal(run_id: str, *, runs_root=None) -> int:
    """只读列出指定运行尚未收敛的失败/取消待记账记录。"""
    from application.ports.run_repository import RunRepositoryError
    from application.ports.terminal_accounting import (
        TerminalAccountingError,
        TerminalRecoveryConflict,
    )

    try:
        recorder = _terminal_recorder(run_id, runs_root=runs_root)
        pending = recorder.list_pending_terminal()
        try:
            recorder.manifest()
        except FileNotFoundError:
            if not pending:
                print(f"运行不存在: {run_id}", file=sys.stderr)
                return EXIT_RUN_NOT_FOUND
            print(
                f"运行 {run_id} 的目录缺失，但仍有 {len(pending)} 条待记账记录；需人工核查。",
                file=sys.stderr,
            )
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        RunRepositoryError,
        TerminalAccountingError,
        TerminalRecoveryConflict,
    ) as error:
        print(f"待记账记录无法完整发现，需人工核查: {error}", file=sys.stderr)
        return EXIT_RUN_INTEGRITY_ERROR
    if not pending:
        print(f"运行 {run_id} 没有待记账终态。")
        return EXIT_SUCCESS
    print(f"运行 {run_id} 待记账终态: {len(pending)}")
    for record in pending:
        registration_error = (
            "无"
            if record.registration_error is None
            else f"{record.registration_error.error_type}: {record.registration_error.message}"
        )
        print(
            f"operation_id={record.operation_id}\tstage={record.stage}\t"
            f"target={record.target_status.value}\treason={record.reason}\t"
            f"cleanup={record.cleanup.state.value}\tcreated_at={record.created_at}\t"
            f"registration_error={registration_error}"
        )
    return EXIT_SUCCESS


def retry_terminal(run_id: str, *, operation_id: str | None = None, runs_root=None) -> int:
    """只重放既有控制记录中的目标终态，不调用测量或硬件清理。"""
    from application.ports.run_repository import RunRepositoryError
    from application.ports.terminal_accounting import (
        TerminalAccountingError,
        TerminalRecoveryConflict,
    )

    try:
        recorder = _terminal_recorder(run_id, runs_root=runs_root)
        if operation_id is None:
            pending = recorder.list_pending_terminal()
            if not pending:
                raise ValueError(f"运行 {run_id} 没有可重放的待记账终态")
            if len(pending) > 1:
                raise ValueError("存在多条待记账终态，必须用 --operation-id 明确目标")
            operation_id = pending[0].operation_id
        manifest = recorder.retry_terminal(operation_id)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        RunRepositoryError,
        TerminalAccountingError,
        TerminalRecoveryConflict,
    ) as error:
        pending = getattr(error, "pending_recovery", None)
        identity = getattr(pending, "operation_id", None) or operation_id or "无法定位"
        commit_state = getattr(error, "commit_state", None)
        if commit_state == "committed":
            headline = "终态已提交但记账未持久化"
        elif commit_state == "unknown":
            headline = "终态提交结果不确定，记账未持久化"
        else:
            headline = "待记账终态重放失败"
        print(
            f"{headline}，operation_id={identity}；需人工核查: {error}",
            file=sys.stderr,
        )
        return EXIT_RUN_INTEGRITY_ERROR
    print(f"已重放 operation_id={operation_id}；运行 {run_id} 已收敛为 {manifest.status.value}。")
    return EXIT_SUCCESS


def _artifact_repair_service(*, runs_root=None):
    """装配历史产物修复用例；只依赖运行目录，不创建测量或硬件端口。"""
    from application.archival_service import ResultArchivalService
    from application.run_history_service import RunHistoryService
    from infrastructure.persistence.artifact_generator import ArchiveArtifactGenerator
    from infrastructure.persistence.run_history_repository import FileRunHistoryRepository
    from infrastructure.persistence.run_repository import RunRepository
    from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

    runs = RunRepository(root=runs_root) if runs_root is not None else RunRepository()

    def _store_factory(run_id: str):
        path = runs.layout(run_id).resume_store_path
        return SqliteResumeStore.for_production(path, create_schema=False)

    return RunHistoryService(
        statuses=FileRunHistoryRepository(runs=runs),
        archival=ResultArchivalService(
            runs=runs,
            generator=ArchiveArtifactGenerator(runs),
            resume_store_factory=_store_factory,
        ),
    )


def _print_stage_repair_details(stages) -> None:
    """多阶段修复时按固定阶段顺序从 ``stages[]`` 输出逐阶段明细。"""
    for item in stages:
        stage = item.stage
        for kind in item.repaired:
            print(f"[{stage}] 已修复产物: {kind.value}")
        for failure in item.failures:
            print(
                f"[{stage}] 产物 {failure.kind.value} 修复失败: {failure.reason}",
                file=sys.stderr,
            )
        if item.unchanged and not item.repaired and not item.failures:
            kinds = ", ".join(kind.value for kind in item.unchanged)
            print(f"[{stage}] 无需修复的产物: {kinds}")


def repair_artifacts(
    run_id: str, *, retry_failed: bool = False, runs_root=None
) -> int:
    """补生成历史运行已登记的交付产物，不重跑测量或改写测量结论。"""
    from application.ports.run_repository import RunRepositoryError
    from application.run_history_service import (
        RunHistoryArgumentError,
        RunHistoryNotFoundError,
    )

    try:
        outcome = _artifact_repair_service(runs_root=runs_root).repair_artifacts(
            run_id, retry_failed=retry_failed
        )
    except RunHistoryNotFoundError as error:
        print(f"运行不存在或未登记: {error}", file=sys.stderr)
        return EXIT_RUN_NOT_FOUND
    except RunHistoryArgumentError as error:
        print(f"归档产物修复参数无效: {error}", file=sys.stderr)
        return EXIT_RUN_INVALID
    except (OSError, ValueError, TypeError, KeyError, RunRepositoryError) as error:
        print(f"归档产物修复失败，需人工核查: {error}", file=sys.stderr)
        return EXIT_RUN_INTEGRITY_ERROR

    multi_stage = len(outcome.stages) > 1
    for kind in outcome.repaired:
        print(f"已修复产物: {kind.value}")
    if outcome.has_failures:
        for failure in outcome.failures:
            print(
                f"产物 {failure.kind.value} 修复失败: {failure.reason}",
                file=sys.stderr,
            )
        if multi_stage:
            _print_stage_repair_details(outcome.stages)
        print("部分产物未修复，需人工核查。", file=sys.stderr)
        return EXIT_RUN_INTEGRITY_ERROR
    if not outcome.changed:
        if outcome.unchanged:
            if multi_stage:
                _print_stage_repair_details(outcome.stages)
            print(f"运行 {run_id} 的交付产物均已完整，无需修复。")
            return EXIT_SUCCESS
        if multi_stage:
            _print_stage_repair_details(outcome.stages)
        print("没有可修复的已登记交付产物。", file=sys.stderr)
        return EXIT_RUN_INVALID
    if multi_stage:
        _print_stage_repair_details(outcome.stages)
    print(f"运行 {run_id} 的归档产物修复完成。")
    return EXIT_SUCCESS


def print_header() -> None:
    """打印标题。"""
    print("=" * 60)
    print("   PA 自动测试系统 - 启动器")
    print("   Power Amplifier Auto Test System")
    print("=" * 60)


def check_environment(silent: bool = False) -> bool:
    """检查运行环境。"""
    if not silent:
        print("正在检查运行环境...")
    python_version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if not silent:
        print(f"   Python 版本: {python_version}（要求 {python_version_requirement()}）")
    python_ok, python_detail = python_version_supported()
    if not python_ok:
        if not silent:
            print(f"   {python_detail}")
        return False
    if not silent:
        print(f"   Conda 环境: {get_conda_environment_name()}")
    environment_name = get_conda_environment_name()
    if environment_name.lower() != EXPECTED_CONDA_ENV.lower():
        if not silent:
            print(
                f"   环境错误: 本项目必须使用 {EXPECTED_CONDA_ENV}，"
                f"当前为 {environment_name}。"
            )
        return False
    interpreter_ok, interpreter_detail = validate_python_interpreter()
    if not interpreter_ok:
        if not silent:
            print(f"   解释器错误: {interpreter_detail}")
        return False
    if not silent:
        print(f"   项目解释器: {interpreter_detail}")
    return True


def get_conda_environment_name() -> str:
    """获取当前 Conda 环境名，兼容直接调用环境解释器的场景。"""
    configured_name = os.environ.get("CONDA_DEFAULT_ENV")
    if configured_name:
        return configured_name
    prefix_name = Path(sys.prefix).name
    return prefix_name or "base"


def locked_dependency_drift(lock_file=None, installed=None) -> LockDrift:
    """按锁文件核对当前解释器的**全部**已安装发行版，包括传递依赖。

    只比对启动器列出的 8 个模块无法证明“环境符合锁文件”，因此这里以锁文件
    为基准逐项核对；锁外多装的包只作为提示返回。
    """
    lock_path = Path(lock_file) if lock_file is not None else PROJECT_ROOT / DEPENDENCY_LOCK_FILE
    current = installed_packages() if installed is None else installed
    return lock_drift(read_lock_packages(lock_path), current)


def check_dependency_lock(silent: bool = False) -> LockDrift | None:
    """核对锁文件与当前环境并打印结果；锁文件不可用时返回 ``None``。"""
    try:
        drift = locked_dependency_drift()
    except DependencyLockError as error:
        if not silent:
            print(f"   依赖锁定清单不可用: {error}")
        return None
    if silent:
        return drift
    if drift.blocking:
        print(f"   与 {DEPENDENCY_LOCK_FILE} 不一致:")
        for item in drift.blocking_messages():
            print(f"      {item}")
    for item in drift.warning_messages():
        print(f"   锁外多余包: {item}")
    if not drift.blocking and not drift.unexpected:
        print(f"   依赖版本与 {DEPENDENCY_LOCK_FILE} 一致（含传递依赖）")
    return drift


def dependency_lock_failed(drift: LockDrift | None) -> bool:
    """锁文件不可用，或锁内依赖缺失/版本不符时为真。"""
    return drift is None or drift.blocking


def check_packages(silent: bool = False) -> Dict[str, Dict[str, object]]:
    """检查 GUI 启动所需依赖包。"""
    if not silent:
        print("正在检查依赖包...")
    packages: Dict[str, Dict[str, object]] = {
        "PySide6": {"required": True, "installed": False, "version": ""},
        "matplotlib": {"required": True, "installed": False, "version": ""},
        "numpy": {"required": True, "installed": False, "version": ""},
        "pandas": {"required": True, "installed": False, "version": ""},
        "pyvisa": {"required": True, "installed": False, "version": "", "error": ""},
        "seaborn": {"required": True, "installed": False, "version": "", "error": ""},
    }
    for package_name, package in packages.items():
        try:
            if importlib.util.find_spec(package_name) is None:
                package["error"] = "未找到模块"
                continue
            module = importlib.import_module(package_name)
        except Exception as error:
            package["error"] = f"导入失败: {error}"
            continue
        package["installed"] = True
        package["version"] = getattr(module, "__version__", "未知版本")
    if not silent:
        for name, info in packages.items():
            status = "已安装" if info["installed"] else "未安装"
            required = "必需" if info["required"] else "可选"
            version = f" ({info['version']})" if info["version"] else ""
            reason = f" - {info['error']}" if info.get("error") else ""
            print(f"   {name}: {status}{version} [{required}]{reason}")
    return packages


def has_missing_required_packages(packages: Dict[str, Dict[str, object]]) -> bool:
    """判断是否缺少必需依赖。"""
    return any(bool(info["required"]) and not bool(info["installed"]) for info in packages.values())


def print_config_validation(result: ConfigValidationResult) -> None:
    """输出配置校验结果。"""
    if result.valid:
        print("配置校验通过。")
    else:
        print("配置校验失败:", file=sys.stderr)
        for issue in result.errors:
            print(f"   错误 [{issue.path}]: {issue.message}", file=sys.stderr)
    for issue in result.warnings:
        print(f"   警告 [{issue.path}]: {issue.message}")


def validate_default_config() -> int:
    """校验默认生产配置，且不连接真实仪器。

    当前配置 ``config.json`` 由程序在首次启动时生成、不再入库；新克隆上它会缺失。
    此时回退校验即将被复制为当前配置的入库模板，并在输出里说明校验对象，而不是把
    “还没启动过 GUI”误报成配置损坏。
    """
    try:
        result = validate_config_file()
    except FileNotFoundError:
        template = selected_config_template(PROJECT_ROOT)
        try:
            result = validate_config_file(template)
        except FileNotFoundError:
            print(
                f"配置文件不存在: config.json；默认模板也不存在: {template.name}",
                file=sys.stderr,
            )
            return EXIT_CONFIG_FILE_ERROR
        except UnicodeDecodeError:
            print(
                f"配置模板不是有效的 UTF-8 文本: {template.name}",
                file=sys.stderr,
            )
            return EXIT_CONFIG_FILE_ERROR
        except ValueError as error:
            print(
                f"配置模板不是有效的 JSON: {template.name}: {error}",
                file=sys.stderr,
            )
            return EXIT_CONFIG_FILE_ERROR
        print(f"当前配置不存在，已校验入库模板: {template.name}")
    except UnicodeDecodeError:
        print("配置文件不是有效的 UTF-8 文本: config.json", file=sys.stderr)
        return EXIT_CONFIG_FILE_ERROR
    except ValueError as error:
        print(f"配置文件不是有效的 JSON: {error}", file=sys.stderr)
        return EXIT_CONFIG_FILE_ERROR
    print_config_validation(result)
    return EXIT_SUCCESS if result.valid else EXIT_CONFIG_ERROR


def launch_gui(silent: bool = False, *, quick_preview: bool = False) -> bool:
    """装配独立 QML 前端；默认入口与 --quick-preview 选择同一生产装配。"""
    if not silent:
        print("正在启动 GUI...")
    try:
        from presentation.qt.quick.configuration_window import run_application

        exit_code = run_application([])
        if exit_code != 0:
            print(
                f"GUI 启动失败: 独立 QML 窗口返回退出码 {exit_code}",
                file=sys.stderr,
            )
            return False
        return True
    except Exception as error:
        print(f"GUI 启动失败: {error}", file=sys.stderr)
        if not silent:
            traceback.print_exc()
        return False


def show_installation_guide(packages: Dict[str, Dict[str, object]]) -> None:
    """显示缺失依赖的安装建议（按锁定清单安装，不在运行时自动安装）。"""
    missing_required = [name for name, info in packages.items() if info["required"] and not info["installed"]]
    if not missing_required:
        return
    print("缺少必需依赖: " + ", ".join(missing_required))
    commands = verification_commands()
    print(f"安装命令（{DEPENDENCY_LOCK_FILE} 已固定版本）:")
    print(f"    {interpreter_command('-m', 'pip', 'install', '-r', DEPENDENCY_LOCK_FILE)}")
    print("安装后核对锁定清单与解释器:")
    print(f"    {commands['dependency_lock']}")
    print(f"    {commands['launcher_check']}")
    print("推荐环境: conda activate Auto_test")


def show_help() -> None:
    """显示帮助信息。"""
    rows = (
        (interpreter_command("launcher.py"), "启动独立 Qt Quick 窗口（默认）"),
        (interpreter_command("launcher.py", "--quick-preview"), "显式选择独立 Qt Quick 窗口（与默认入口相同）"),
        (verification_commands()["launcher_check"], "检查 Python 和依赖包"),
        (verification_commands()["dependency_lock"], "核对依赖锁定清单与当前环境"),
        (verification_commands()["static_quality"], "静态质量门禁（异常写法、输出、旧入口导入）"),
        (verification_commands()["config_validation"], "只读校验 config.json，不连接仪器"),
        (interpreter_command("launcher.py", "--list-runs"), "列出运行目录及状态"),
        (interpreter_command("launcher.py", "--list-pending-recovery"), "只读列出待续清的已认领隔离项"),
        (interpreter_command("launcher.py", "--recover-pending"), "显式续清已认领隔离项，需人工核查时失败"),
        (interpreter_command("launcher.py", "--pending-terminal", "RUN_ID"), "只读列出运行未收敛的待记账终态"),
        (interpreter_command("launcher.py", "--retry-terminal", "RUN_ID"), "按待记账控制记录重放终态，不调用测量或清理"),
        (interpreter_command("launcher.py", "--retry-terminal", "RUN_ID", "--operation-id", "ID"), "只重放指定终态操作"),
        (interpreter_command("launcher.py", "--repair-artifacts", "RUN_ID"), "按 manifest 登记摘要补生成缺失的归档产物"),
        (interpreter_command("launcher.py", "--repair-artifacts", "RUN_ID", "--retry-failed"), "补生成缺失产物并显式重试失败产物，不调用测量"),
        (interpreter_command("launcher.py", "--run-id", "RUN_ID"), "离线查看运行 manifest 和结果文件"),
        (interpreter_command("launcher.py", "--verify-run", "RUN_ID"), "校验运行文件与配置快照"),
        (interpreter_command("launcher.py", "--resume-run", "RUN_ID"), "离线执行恢复前置检查，不启动测量"),
        (verification_commands()["release_manifest"], "生成可回滚发布清单和运行标识"),
        (interpreter_command("launcher.py", "--help"), "显示本帮助"),
    )
    width = max(len(command) for command, _ in rows)
    print(
        f"使用方法（解释器取自 .env 的 AUTO_TEST_PYTHON，要求 Python "
        f"{python_version_requirement()}，不使用裸 python）:"
    )
    for command, description in rows:
        print(f"    {command.ljust(width)}   {description}")
    print("    上述运行命令可附加 --runs-root PATH 指定离线运行根目录")
    print("    说明: 默认入口与 --quick-preview 均启动独立 Qt Quick 窗口")
    print()
    print("退出码:")
    for line in (
        "   0  成功",
        "   2  参数错误（含已退役参数）或 --validate-config 配置校验失败",
        "   3  --validate-config 配置文件不存在或 JSON 无效",
        "   4  Python 运行环境不满足要求",
        "   5  缺少 GUI 必需依赖",
        "   6  GUI 启动失败",
    ):
        print(line)


def build_argument_parser() -> argparse.ArgumentParser:
    """构造启动器参数解析器。"""
    parser = argparse.ArgumentParser(
        description=(
            "PA 自动测试系统启动器；无入口参数时默认启动独立 Qt Quick 窗口，"
            "--quick-preview 选择同一入口"
        )
    )
    command_group = parser.add_mutually_exclusive_group()
    command_group.add_argument("--check", "-c", action="store_true", help="检查 Python 和 GUI 依赖")
    command_group.add_argument("--validate-config", action="store_true", help="只读校验配置，不连接仪器")
    command_group.add_argument("--run-id", metavar="RUN_ID", help="离线查看指定运行的 manifest、阶段和结果")
    command_group.add_argument("--resume-run", metavar="RUN_ID", help="按 run_id 执行离线恢复前置检查，不启动测量")
    command_group.add_argument("--verify-run", metavar="RUN_ID", help="校验运行文件与配置快照")
    command_group.add_argument("--list-runs", action="store_true", help="列出运行及状态")
    command_group.add_argument(
        "--list-pending-recovery", action="store_true", help="只读列出待续清的已认领隔离项"
    )
    command_group.add_argument(
        "--recover-pending", action="store_true", help="显式续清已认领隔离项，不发起新删除"
    )
    command_group.add_argument(
        "--pending-terminal", metavar="RUN_ID", help="只读列出运行未收敛的待记账终态"
    )
    command_group.add_argument(
        "--retry-terminal", metavar="RUN_ID", help="按待记账控制记录重放终态，不调用测量或清理"
    )
    command_group.add_argument(
        "--repair-artifacts", metavar="RUN_ID", help="补生成历史运行已登记的缺失归档产物，不调用测量"
    )
    parser.add_argument(
        "--retry-failed", action="store_true", help="与 --repair-artifacts 连用，显式重试失败产物一次"
    )
    parser.add_argument(
        "--operation-id", metavar="ID", help="与 --retry-terminal 连用，指定唯一目标操作"
    )
    command_group.add_argument(
        "--quick-preview", action="store_true", help="显式选择独立 Qt Quick 窗口（与默认入口相同）"
    )
    parser.add_argument("--runs-root", metavar="PATH", help="指定 runs 目录（离线归档或迁移目录）")
    parser.add_argument("--silent", action="store_true", help="隐藏常规启动输出")
    return parser


def main(argv: object = None) -> int:
    """运行启动器并返回可供脚本使用的退出码。"""
    arguments = list(sys.argv[1:] if argv is None else argv)
    if "--widgets" in arguments:
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        print(
            "--widgets 已退役：原 Widgets 混合窗口已移除，不再作为启动入口；"
            "请使用默认入口或 --quick-preview 启动独立 Qt Quick 窗口。",
            file=sys.stderr,
        )
        return 2
    parser = build_argument_parser()
    try:
        parsed = parser.parse_args(arguments)
    except SystemExit as error:
        return int(error.code)
    if parsed.operation_id and not parsed.retry_terminal:
        parser.print_usage(sys.stderr)
        print("--operation-id 必须与 --retry-terminal 连用", file=sys.stderr)
        return 2
    if parsed.retry_failed and parsed.repair_artifacts is None:
        parser.print_usage(sys.stderr)
        print("--retry-failed 必须与 --repair-artifacts 连用", file=sys.stderr)
        return 2
    silent_mode = parsed.silent
    try:
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        os.chdir(PROJECT_ROOT)
        # 所有入口都验证同一项目解释器；只读命令仍不会初始化日志或设备。
        interpreter_ok, interpreter_detail = validate_python_interpreter()
        if not interpreter_ok:
            if not silent_mode or parsed.check:
                print(f"运行环境错误: {interpreter_detail}", file=sys.stderr)
            return EXIT_ENVIRONMENT_ERROR
        version_ok, version_detail = python_version_supported()
        if not version_ok:
            # 连只读命令也不接受 3.11 之外的解释器，避免配置校验结论与运行环境脱节。
            if not silent_mode or parsed.check:
                print(f"运行环境错误: {version_detail}", file=sys.stderr)
            return EXIT_ENVIRONMENT_ERROR
        if parsed.validate_config:
            # 只读校验命令：保持无文件副作用，不初始化日志，也不检查依赖包。
            return validate_default_config()
        if parsed.run_id:
            return inspect_run(parsed.run_id, runs_root=parsed.runs_root)
        if parsed.resume_run:
            return inspect_run(parsed.resume_run, resume=True, runs_root=parsed.runs_root)
        if parsed.verify_run:
            return inspect_run(parsed.verify_run, verify=True, runs_root=parsed.runs_root)
        if parsed.list_runs:
            return list_runs(runs_root=parsed.runs_root)
        if parsed.list_pending_recovery:
            return list_pending_recovery(runs_root=parsed.runs_root)
        if parsed.recover_pending:
            return recover_pending(runs_root=parsed.runs_root)
        if parsed.pending_terminal:
            return list_pending_terminal(parsed.pending_terminal, runs_root=parsed.runs_root)
        if parsed.retry_terminal:
            return retry_terminal(
                parsed.retry_terminal,
                operation_id=parsed.operation_id,
                runs_root=parsed.runs_root,
            )
        if parsed.repair_artifacts is not None:
            return repair_artifacts(
                parsed.repair_artifacts,
                retry_failed=parsed.retry_failed,
                runs_root=parsed.runs_root,
            )
        if not silent_mode:
            print_header()
        if not check_environment(silent_mode):
            return EXIT_ENVIRONMENT_ERROR
        packages = check_packages(silent_mode)
        drift = check_dependency_lock(silent_mode)
        if parsed.check:
            # 依赖检查命令：保持无文件副作用，不初始化日志。
            show_installation_guide(packages)
            if dependency_lock_failed(drift):
                return EXIT_DEPENDENCY_ERROR
            return EXIT_DEPENDENCY_ERROR if has_missing_required_packages(packages) else EXIT_SUCCESS
        if has_missing_required_packages(packages):
            if not silent_mode:
                show_installation_guide(packages)
            return EXIT_DEPENDENCY_ERROR

        # 启动 GUI 不校验配置：界面本身就是配置编辑器，配置缺失或有问题时必须先能打开，
        # 用户才能在界面里扫描设备、生成并保存新配置。运行就绪性由“创建运行”边界
        # （prepare_configuration / create_run_snapshot）保证；需要只读诊断时用
        # ``--validate-config``。
        # 阶段 0.3：进入 GUI 前初始化最小日志；失败不阻断启动。
        try:
            setup_logging()
        except Exception as logging_error:
            if not silent_mode:
                print(f"日志初始化失败（忽略）: {logging_error}")
        return EXIT_SUCCESS if launch_gui(
            silent=silent_mode,
            quick_preview=parsed.quick_preview,
        ) else EXIT_GUI_ERROR
    except KeyboardInterrupt:
        if not silent_mode:
            print("\n用户中断程序")
        return EXIT_INTERRUPTED
    except Exception as error:
        if not silent_mode:
            print(f"启动器发生未处理异常: {error}", file=sys.stderr)
            traceback.print_exc()
        return EXIT_GUI_ERROR


if __name__ == "__main__":
    sys.exit(main())
