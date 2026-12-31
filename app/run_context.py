"""Application composition for preparing a run before hardware access.

运行数据契约 :class:`application.dto.prepared_run.PreparedRun` 归 application；
这里只保留创建与重开运行的装配函数。业务判据仍来自
``application.run_service`` 与 ``domain.configuration.rules``，不在此新增规则。
"""

from __future__ import annotations

import platform
from pathlib import Path
from typing import Any, Mapping

from application.dto.prepared_run import PreparedRun as _PreparedRun
from application.ports.config_repository import ConfigurationLoadResult
from application.ports.run_repository import RunRepositoryPort
from application.simulation_run import reject_simulated_run
from application.run_service import (
    RunSnapshot,
    create_run_snapshot,
    ensure_run_resumable,
    find_run_hardware_config,
    load_hardware_config,
    load_run_configuration,
    read_run_configuration_snapshot,
)
from domain.configuration.rules import validate_hardware_connections
from domain.models import RunContext
from domain.run.models import generate_run_id
from infrastructure.filesystem.paths import DEFAULT_PATHS, PathService
from infrastructure.persistence.run_repository import RunRepository


__all__ = [
    "create_prepared_run",
    "environment_version",
    "load_prepared_run",
]


def create_prepared_run(
    loaded: ConfigurationLoadResult,
    *,
    run_id: str | None = None,
    software_version: str = "unknown",
    git_commit: str | None = None,
    config_path: Path | None = None,
    paths: PathService | None = None,
    run_repository: RunRepositoryPort | None = None,
    hardware_config: Mapping[str, Any],
) -> _PreparedRun:
    """Create an immutable run snapshot (``runs/<run_id>/``).

    This is the step-3 "创建运行" entry point: the configuration is validated as
    a complete run, then frozen through the run repository port.  ``hardware_config``
    is **required by the run contract** and freezes the hardware assembly
    configuration inside the run directory (``inputs/hardware_config.json``), so
    the created run is always resumable via :func:`load_prepared_run` and later
    stages never read the global mutable ``config.json``.  Passing ``None`` or a
    non-mapping value fails before any run directory is created.
    """
    if hardware_config is None:
        raise ValueError(
            "运行契约必须包含硬件配置快照：create_prepared_run 的 "
            "hardware_config 不能为 None，缺少硬件配置的运行无法恢复"
        )
    _require_connectable_hardware(hardware_config)
    repository = run_repository if run_repository is not None else RunRepository(paths=paths)
    snapshot: RunSnapshot = create_run_snapshot(
        loaded,
        run_repository=repository,
        run_id=run_id or generate_run_id(),
        software_version=software_version,
        git_commit=git_commit,
        hardware_config=hardware_config,
    )
    context = RunContext.from_resource_mapping(
        loaded.configuration.run_mapping.to_dict(),
        run_id=snapshot.run_id,
        software_version=software_version,
    )
    return _PreparedRun(
        loaded.configuration,
        context,
        Path(snapshot.run_directory),
        config_path,
        repository,
        snapshot.hardware_config_path,
        hardware_config,
    )


def _require_connectable_hardware(hardware_config: Mapping[str, Any]) -> None:
    """创建运行目录之前拒绝存在供电连接冲突的硬件配置。

    正式运行映射的校验只看 ``run_mapping``；硬件装配读的是 ``instruments`` /
    ``power_supply_assignment``，其中的连接冲突（两台会被连接的电源共用同一个 VISA
    地址、同一物理通道同时供 DUT 与驱动功放、分配引用了未绑定的电源）只在这一段可见。
    这些冲突在装配阶段（``instrument.measurement_factory``）同样会失败，但那时运行目录
    与冻结快照已经写好，留下一份“建好了却连不上”的运行。这里放在唯一创建运行的入口，
    规则本身仍只有 :func:`domain.configuration.rules.validate_hardware_connections`
    一份，消息里点名具体字段（步骤 11）。

    只拦连接冲突，不重复字段完整性校验：通道保护值缺失之类由配置页保存与
    ``launcher --validate-config`` 负责。
    """
    result = validate_hardware_connections(dict(hardware_config))
    if not result.valid:
        details = "; ".join(f"{issue.path}: {issue.message}" for issue in result.errors)
        raise ValueError(f"硬件配置的供电连接存在冲突，不能连接仪器: {details}")


def load_prepared_run(
    run_id: str,
    *,
    config_path: Path | None = None,
    paths: PathService | None = None,
    run_repository: RunRepositoryPort | None = None,
) -> _PreparedRun:
    """Reconstruct a :class:`PreparedRun` from an existing ``runs/<run_id>/`` run.

    This is the step-7 "reopen by run_id" entry point.  It refuses to reopen a
    terminal run and requires the frozen hardware configuration snapshot to be
    present and checksum-verified, so a reopened run always assembles hardware
    from its own frozen configuration rather than the global ``config.json``.
    """
    repository = run_repository if run_repository is not None else RunRepository(paths=paths)
    if not repository.run_exists(run_id):
        raise FileNotFoundError(f"运行不存在或结构不完整: {run_id}")
    ensure_run_resumable(repository.load_manifest(run_id))
    # 仿真运行是一次性运行：不提供“加载运行”恢复入口，也不能被当成真机运行继续
    # 测量。标记缺失/损坏时失败关闭；旧临时仿真根与持久 Mock 根下的目录都按仿真拒绝。
    default_roots = (
        DEFAULT_PATHS.simulation_root,
        DEFAULT_PATHS.simulation_resume_root,
    )
    if paths is not None:
        default_roots = default_roots + (
            paths.simulation_root,
            paths.simulation_resume_root,
        )
    reject_simulated_run(
        repository,
        run_id,
        run_directory=repository.layout(run_id).run_directory,
        default_simulation_roots=default_roots,
    )
    payload = read_run_configuration_snapshot(repository, run_id)
    hardware_config_path = find_run_hardware_config(repository, run_id)
    hardware_config = load_hardware_config(repository, run_id)
    loaded = load_run_configuration(repository, run_id, payload=payload)
    if not loaded.valid:
        details = "; ".join(f"{issue.path}: {issue.message}" for issue in loaded.validation.errors)
        raise ValueError(f"运行 {run_id} 的配置快照校验失败: {details}")
    configuration = loaded.configuration
    context = RunContext.from_resource_mapping(
        configuration.run_mapping.to_dict(),
        run_id=run_id,
        software_version=environment_version(),
    )
    layout = repository.layout(run_id)
    return _PreparedRun(
        configuration,
        context,
        Path(layout.run_directory),
        config_path,
        repository,
        hardware_config_path,
        hardware_config,
    )


def environment_version() -> str:
    """Return a stable, dependency-free software identity for run metadata."""
    return f"python-{platform.python_version()}"
