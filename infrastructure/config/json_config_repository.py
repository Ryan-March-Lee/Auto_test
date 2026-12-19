"""JSON 配置仓储。

配置对象由 ``domain.configuration`` 定义；本模块是**应用配置 JSON 的唯一持久化入口**：

- 读取：文档读取原语只有 ``infrastructure.config.json_io`` 一处（``load_json_object`` /
  ``load_config_file``），本模块的 ``load()`` 只在其上解析正式 schema，不自己打开文件。
  支持单文件组合配置（根节点包含 ``schema_version``（``"1.2"``）、``test_plan`` 和
  ``run_mapping``，与配置页面保存出的文件一致），或拆分配置（一个正式测试方案文件加
  一个正式运行映射文件）；
- 写入：只有 :meth:`JsonConfigurationRepository.save_document`。配置页面保存、旧电源
  配置编写服务等生产写入点都只委托它，因此正式配置的序列化格式（缩进、UTF-8、非 ASCII
  字符策略）与原子替换策略只在这里定义一次。

边界分工（刻意不合并）：

- **读取与写入各自只有一处实现**：配置文件文档的读取走
  ``infrastructure.config.json_io``（GUI 适配器、启动器校验和本模块的 ``load()`` 共用），
  写入走 :meth:`JsonConfigurationRepository.save_document`；本模块不提供第二个文档读取
  入口，也不在 ``load()`` 之外解析正式 schema。
- **校验与持久化分开**：本模块只解析和落盘，正式 schema 的编写/校验由
  ``application.configuration_authoring``（配置页保存）与
  ``infrastructure.config.validation``（文件级校验）负责，写入口不做“顺手修好”。
- **运行快照不属于本模块**：``runs/<run_id>/config.json`` 等冻结快照由运行仓储
  （``infrastructure.persistence.run_repository``）创建并登记 manifest，配置仓储不写
  任何运行目录。

旧版 ``config.json`` 的自动转换已删除。缺失必需段或 schema 版本不匹配时返回
带明确校验错误的加载结果，由调用方在硬件动作前失败。
"""

from __future__ import annotations

import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from application.configuration_authoring import (
    ConfigurationAuthoringError,
    ConfigurationAuthoringService,
    ConfigurationEditingDocument,
    has_editing_section,
)
from application.ports.config_repository import (
    ConfigurationLoadResult,
    ConfigurationRepository as ConfigurationRepositoryPort,
    PathLike,
)
from application.ports.gui_data_service import ConfigurationBackupError
from domain.configuration.document import RunConfiguration
from domain.configuration.mapping import RunResourceMapping
from domain.configuration.plan import TestPlan
from domain.configuration.types import ConfigIssue, ConfigValidationResult
from domain.configuration.validation_document import validate_run_configuration
from domain.configuration.versions import (
    READABLE_SCHEMA_VERSIONS,
    SUPPORTED_SCHEMA_VERSION,
)
from infrastructure.config.json_io import load_json_object
from infrastructure.filesystem.atomic_json import write_json_atomic

# 根配置重建的备份只落在目标文件同级的这个目录：保留全部代际，不自动清理。
_BACKUP_DIRECTORY_NAME = "config_backups"
# 备份文件名里的版本片段只接受安全字符，避免磁盘上的版本值把路径拼出目录外。
_SAFE_BACKUP_VERSION = re.compile(r"^[A-Za-z0-9_.-]+$")
_UNKNOWN_BACKUP_VERSION = "unknown"


def load_json(path: PathLike) -> dict:
    """读取 JSON 对象，保留配置仓储的文件读取语义。"""
    return load_json_object(path)


def load_test_plan(path: PathLike) -> TestPlan:
    return TestPlan.from_dict(load_json(path))


def load_run_mapping(path: PathLike) -> RunResourceMapping:
    return RunResourceMapping.from_dict(load_json(path))


def load_run_configuration(plan_path: PathLike, mapping_path: PathLike) -> RunConfiguration:
    return RunConfiguration(load_test_plan(plan_path), load_run_mapping(mapping_path))


def load_combined_configuration(
    document: Mapping[str, Any], *, require_runnable: bool = True
) -> ConfigurationLoadResult:
    """把单文件正式组合配置解析为运行配置。

    只接受正式 schema；缺失 ``test_plan`` / ``run_mapping`` 或根 ``schema_version``
    不匹配时，在返回结果中给出明确错误，不做任何旧格式推断。

    ``require_runnable=False`` 时跳过“能不能开始运行”的电源规则，仅供保存/迁移写盘
    校验一份尚未排序、但结构完整的配置；读取、启动器校验与创建运行仍用默认值。
    """
    errors: list[ConfigIssue] = []
    root_version = document.get("schema_version")
    readable = " 或 ".join(READABLE_SCHEMA_VERSIONS)
    if root_version == "1.0":
        # 1.0 根配置已明确退役：只给“停止支持 + 按模板重新创建”的出口，不提供读取、
        # 转换或原地保留现场值。未知/更高版本仍走下面的通用文案，不能混入重建提示。
        errors.append(
            ConfigIssue(
                "error",
                "schema_version",
                "配置版本 1.0 已停止支持，不能读取；请按当前模板重新创建配置"
                f"（写入版本 {SUPPORTED_SCHEMA_VERSION}）",
            )
        )
    elif root_version not in READABLE_SCHEMA_VERSIONS:
        errors.append(
            ConfigIssue(
                "error",
                "schema_version",
                f"配置根节点 schema_version 必须是 {readable}，收到 {root_version!r}",
            )
        )
    plan_data = document.get("test_plan")
    mapping_data = document.get("run_mapping")
    if not isinstance(plan_data, Mapping):
        errors.append(ConfigIssue("error", "test_plan", "缺少正式测试方案配置段"))
        plan_data = {}
    if not isinstance(mapping_data, Mapping):
        errors.append(ConfigIssue("error", "run_mapping", "缺少正式运行映射配置段"))
        mapping_data = {}
    # 规则 18：组合配置的三处版本必须同值；拆分文件与运行快照没有根可比，不套这条。
    for section, data in (("test_plan", plan_data), ("run_mapping", mapping_data)):
        if root_version in READABLE_SCHEMA_VERSIONS and data.get(
            "schema_version"
        ) != root_version:
            errors.append(
                ConfigIssue(
                    "error",
                    f"{section}.schema_version",
                    f"{section}.schema_version 必须与根节点一致（{root_version}）",
                )
            )
    # 规则 17：当前版本组合文档的正式段必须等于“用编辑段重新编写”的结果。是否带编辑段
    # 由 authoring 的统一判据回答（任一编辑段字段即可），不能只看某一个字段；拆分文件
    # 与运行快照不经过本入口。1.1 文档保存时才重写，不做该比对。
    if root_version == READABLE_SCHEMA_VERSIONS[-1] and has_editing_section(document):
        try:
            stale = ConfigurationAuthoringService().stale_formal_sections(
                ConfigurationEditingDocument.from_mapping(document)
            )
        except ConfigurationAuthoringError as failure:
            # 当前版本走到这里的 authoring 错误是编辑段自身的结构冲突（例如
            # ``power_scan_plans`` 与旧标量并存）。它不是“正式段过期”，但同样必须
            # 让读取方看到，不能吞掉后当作一份可用配置。
            errors.append(
                ConfigIssue(
                    "error",
                    getattr(failure, "path", "configuration"),
                    str(failure),
                )
            )
            stale = ()
        for issue in stale:
            errors.append(
                ConfigIssue("error", issue.path, issue.message)
            )
    configuration = RunConfiguration(
        TestPlan.from_dict(plan_data),
        RunResourceMapping.from_dict(mapping_data),
    )
    validation = validate_run_configuration(
        configuration, require_runnable=require_runnable
    )
    if errors:
        validation = ConfigValidationResult(
            errors=errors + validation.errors,
            warnings=validation.warnings,
        )
    return ConfigurationLoadResult(configuration=configuration, validation=validation)


class JsonTestPlanRepository:
    def load(self, path: PathLike) -> TestPlan:
        return TestPlan.from_dict(load_json_object(path))


class JsonRunMappingRepository:
    def load(self, path: PathLike) -> RunResourceMapping:
        return RunResourceMapping.from_dict(load_json_object(path))


def _backup_before_version_change(path: Path, document: Any) -> Path | None:
    """版本变化写回前把磁盘上的原文件复制到同级 ``config_backups/``。

    只在“目标文件已存在、且磁盘文档的 ``schema_version`` 与待写文档不同”时备份：
    同版本覆盖、首次写入与非映射载荷都不产生备份。非映射载荷仍交给原子写入原语以
    原有 ``ValueError("JSON 根节点必须是映射")`` 拒绝，这里不新增第二份载荷校验，也不
    读取它的 ``schema_version``。磁盘文档不可读或不是 JSON 对象时无法判断版本是否
    变化，按 ``unknown`` 版本照样留副本。

    备份失败在写入**之前**抛 :class:`ConfigurationBackupError` 并中止，原文件保持
    原样、调用方不会看到半份新配置；本次若已写出半成品副本则尽力删除，删不掉也不能
    把失败记成成功。目标备份文件已存在（同一秒、同一版本段产生的同名副本）时同样在
    写入前失败关闭：不覆盖既有副本、不清除它，也不写回，原文件与既有副本都保持原样；
    正常备份文件名与 UTC 时间戳格式不变。备份成功不改变写入语义：写回失败时原文件由
    原子写入保留，已完成的副本一并保留。备份全部代际都保留，不自动清理。

    该 helper 只使用传入的 ``path``：不读取默认配置路径，也不新增公开持久化方法。
    """
    if not isinstance(document, Mapping):
        return None
    if not path.exists():
        return None
    try:
        on_disk = load_json_object(path)
    except (OSError, ValueError, TypeError):
        version_segment = _UNKNOWN_BACKUP_VERSION
    else:
        disk_version = on_disk.get("schema_version")
        if disk_version == document.get("schema_version"):
            return None
        version_segment = (
            disk_version
            if isinstance(disk_version, str)
            and _SAFE_BACKUP_VERSION.fullmatch(disk_version)
            else _UNKNOWN_BACKUP_VERSION
        )
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = (
        path.parent
        / _BACKUP_DIRECTORY_NAME
        / f"{path.name}.{version_segment}.{timestamp}.json"
    )
    if backup_path.exists():
        # 同名副本（同一 UTC 秒 + 同一版本段）已经存在：不能静默覆盖上一代备份。
        raise ConfigurationBackupError(
            "更新配置前备份原文件失败，已中止写入（原文件未改动）："
            f"备份文件已存在，拒绝覆盖既有副本: {backup_path}"
        )
    try:
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, backup_path)
    except OSError as error:
        # 只清理本次新建的半成品副本；同名既有副本已在上面失败关闭，不会走到这里。
        try:
            backup_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise ConfigurationBackupError(
            "更新配置前备份原文件失败，已中止写入（原文件未改动）: "
            f"{backup_path}: {error}"
        ) from error
    return backup_path


class JsonConfigurationRepository(ConfigurationRepositoryPort):
    """正式配置仓储：在共享读取边界上解析组合/拆分配置，写入只经 :meth:`save_document`。"""

    # -- 持久化（唯一写入口）------------------------------------------------

    def save_document(self, path: PathLike, document: Mapping[str, Any]) -> Path:
        """写入正式用户配置文件。

        这是生产代码里**唯一**的配置写入实现：GUI 配置适配器（
        :class:`infrastructure.gui_data_service.JsonConfigurationAdapter`）只委托本方法，
        因此正式格式（``indent=4``、UTF-8、非 ASCII 原样保留）与
        “临时文件 + fsync + 原子替换”的失败语义只有一份实现。

        本方法只负责持久化：它不解释配置 schema，也不做任何修复或降级；写入内容必须
        是调用方已经编写/校验过的正式文档，否则原样写入并由读取边界报错。非映射载荷
        由原子写入原语拒绝（``ValueError``），不会产生半份文件。

        版本变化时先备份磁盘上的原文件（:func:`_backup_before_version_change`）：目标
        文件已存在且磁盘 ``schema_version`` 与待写文档不同（含磁盘文档不可读）时，先把
        原文件逐字节复制到同级 ``config_backups/``；备份失败在写入前抛
        :class:`ConfigurationBackupError` 并中止，写回失败的其他 ``OSError`` 原样上抛，
        两种失败可判别。

        读取不在本方法的作用范围内：配置文件文档的读取统一走
        ``infrastructure.config.json_io``（``load_json_object`` / ``load_config_file``），
        本仓储因此不再提供第二套文档读取入口。
        """
        destination = Path(path)
        _backup_before_version_change(destination, document)
        return write_json_atomic(destination, document, indent=4, ensure_ascii=False)

    # -- 正式配置模型 -------------------------------------------------------

    def load(self, plan_path: PathLike, mapping_path: PathLike | None = None) -> ConfigurationLoadResult:
        if mapping_path is None:
            return load_combined_configuration(load_json_object(plan_path))

        configuration = RunConfiguration(
            TestPlan.from_dict(load_json_object(plan_path)),
            RunResourceMapping.from_dict(load_json_object(mapping_path)),
        )
        return ConfigurationLoadResult(
            configuration=configuration,
            validation=validate_run_configuration(configuration),
        )

    def load_for_run(self, path: PathLike, mapping_path: PathLike | None = None) -> ConfigurationLoadResult:
        """应用层运行前预检入口；新应用代码应使用 application.configuration_service。"""
        from application.configuration_service import load_for_run

        return load_for_run(self, path, mapping_path)


TestPlanRepository = JsonTestPlanRepository
RunMappingRepository = JsonRunMappingRepository
ConfigurationRepository = JsonConfigurationRepository


__all__ = [
    "load_json",
    "load_test_plan",
    "load_run_mapping",
    "load_run_configuration",
    "load_combined_configuration",
    "JsonTestPlanRepository",
    "JsonRunMappingRepository",
    "JsonConfigurationRepository",
    "TestPlanRepository",
    "RunMappingRepository",
    "ConfigurationRepository",
]
