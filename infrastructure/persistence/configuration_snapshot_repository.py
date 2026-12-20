"""文件系统配置快照仓储。

布局固定为::

    test_results/configurations/<名称>_<YYYYMMDD_HHMM>/<名称>.json
    test_results/configurations/<名称>_<YYYYMMDD_HHMM>/metadata.json

同一用户名称再次保存时，查找已有快照并**整代替换**其中的配置文件与元数据；新名称
才创建新的带时间后缀目录。``metadata.json`` 只保存展示、审计与界面恢复信息，不承载
正式配置字段，因此配置文件仍可直接交给现有配置加载器。仪器排布页的九宫格格位以
``rack_slots`` 单独记录在这里，不进入正式配置文档。

一致性与失败语义：

- 配置文件和元数据先写进同一根目录下的暂存目录，再用目录替换提交。读取方只会看到
  上一代完整快照或下一代完整快照，不会读到“新配置配旧元数据”；
- 提交前失败会删除暂存目录，目标快照保持原样；
- 目录替换中途失败会恢复备份目录；进程中断留下的备份/暂存目录在下次访问时恢复或
  清理，不会成为可加载的“半代快照”；
- 仓储在进程内串行化保存、列举和加载，避免同名并发写互相覆盖暂存目录。
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from application.dto.configuration_snapshots import (
    configuration_folder_name,
    validate_configuration_name,
)
from application.ports.configuration_snapshots import ConfigurationSnapshot
from application.ports.gui_data_service import ConfigurationBackupError
from application.ports.types import PathLike
from infrastructure.config.json_io import load_json_object
from infrastructure.filesystem.atomic_json import write_json_atomic
from infrastructure.filesystem.paths import (
    DEFAULT_PATHS,
    PathService,
)

logger = logging.getLogger(__name__)

_METADATA_FILENAME = "metadata.json"
_METADATA_SCHEMA = "auto_test.configuration_snapshot/1"
#: 版本变化前旧快照的归档目录放在快照根下，名字以点开头，不会被 ``list()``
#: 当作普通快照列出，也不匹配暂存/备份目录的恢复正则。
_ARCHIVE_DIRECTORY_NAME = ".archive"
#: 与仪器排布页的 3×3 九宫格一致；元数据只接受这个范围内的格位下标。
_RACK_SLOT_COUNT = 9
#: 暂存/备份目录名：``.<目标目录名>.staging-<uuid>``。点前缀让用户目录列表不把它
#: 当成快照；UUID 后缀用于精确识别进程中断留下的目录。
_TRANSIENT_DIRECTORY = re.compile(
    r"^\.(?P<target>.+)\.(?P<kind>staging|backup)-(?P<token>[0-9a-f]{32})$"
)
#: 进程内串行化配置快照的保存、列举和加载。跨进程并发不由本模块承诺；桌面应用
#: 只有一个快照写入进程，全局锁比按根目录维护锁表更简单且不会漏掉暂存/恢复。
_SAVE_LOCK = threading.RLock()


def _saved_at(now: datetime | None) -> str:
    moment = now or datetime.now().astimezone()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def _folder_moment(now: datetime | None) -> datetime:
    """目录名与保存时间共用一个时刻，避免午夜前后落到不同日期。"""
    return now or datetime.now().astimezone()


def _archive_stamp(moment: datetime) -> str:
    """归档目录名使用的 UTC 时间戳，固定 ``YYYYMMDDTHHMMSSZ`` 且无冒号。"""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _clean_rack_slots(value: Any) -> dict[str, int]:
    """清洗九宫格排布元数据：只保留合法电源键与 0..8 的整数格位。

    排布是界面恢复信息，坏数据不能让整份快照不可加载；清洗后为空就当作没有保存
    过排布，界面会按配置顺序补位。
    """
    if not isinstance(value, Mapping):
        return {}
    cleaned: dict[str, int] = {}
    for raw_key, raw_index in value.items():
        key = str(raw_key or "").strip()
        if not key or key in cleaned or isinstance(raw_index, bool):
            continue
        try:
            index = int(raw_index)
        except (TypeError, ValueError):
            continue
        if 0 <= index < _RACK_SLOT_COUNT:
            cleaned[key] = index
    return cleaned


class FileConfigurationSnapshotRepository:
    """把用户命名配置保存到独立目录的适配器。"""

    def __init__(
        self,
        root: PathLike | None = None,
        *,
        paths: PathService | None = None,
        bundled_mock_config: PathLike | None = None,
    ) -> None:
        if root is not None and paths is not None:
            raise ValueError("root 与 paths 只能提供一个")
        self.root = (
            Path(root).expanduser()
            if root is not None
            else (paths or DEFAULT_PATHS).configuration_snapshots_dir
        ).resolve()
        self.bundled_mock_config = (
            Path(bundled_mock_config).expanduser().resolve()
            if bundled_mock_config is not None
            else None
        )

    def save(
        self,
        display_name: str,
        configuration: Mapping[str, Any],
        *,
        rack_slots: Mapping[str, int] | None = None,
        now: datetime | None = None,
    ) -> ConfigurationSnapshot:
        name = validate_configuration_name(display_name)
        if not isinstance(configuration, Mapping):
            raise ValueError("配置快照必须是对象")
        layout = _clean_rack_slots(rack_slots)

        with _SAVE_LOCK:
            self._recover_interrupted_commits()
            moment = _folder_moment(now)
            saved_at = _saved_at(moment)
            existing = self._existing_for_name(name)
            if existing is None:
                directory = self.root / configuration_folder_name(name, now=moment)
            else:
                # 同名配置整代覆盖，保留首次创建的时间后缀；saved_at 记录本次保存时间。
                directory = existing.directory
            configuration_path = directory / f"{name}.json"
            metadata_path = directory / _METADATA_FILENAME
            if existing is not None:
                self._archive_before_version_change(existing, configuration, moment)
            staging = self._transient_path(directory, "staging")
            staging.mkdir(parents=True, exist_ok=False)
            try:
                write_json_atomic(staging / configuration_path.name, configuration)
                metadata: dict[str, Any] = {
                    "schema": _METADATA_SCHEMA,
                    "display_name": name,
                    "configuration_file": configuration_path.name,
                    "saved_at": saved_at,
                }
                if layout:
                    metadata["rack_slots"] = layout
                write_json_atomic(staging / _METADATA_FILENAME, metadata)
                self._commit_staging(staging, directory)
            finally:
                # 提交成功时暂存目录已被移走；失败或中断时这里保证不留下可被误读的
                # 目录。目录替换提交过程中移走的备份由 _commit_staging 自己负责。
                if staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)
            return ConfigurationSnapshot(
                display_name=name,
                directory=directory,
                configuration_path=configuration_path,
                metadata_path=metadata_path,
                saved_at=saved_at,
                rack_slots=layout or None,
            )

    def load(self, path: PathLike) -> Mapping[str, Any]:
        with _SAVE_LOCK:
            self._recover_interrupted_commits()
            candidate = self._require_configuration_path(path)
            document = load_json_object(candidate)
            if not isinstance(document, dict):
                raise ValueError("配置快照根节点必须是对象")
            return document

    def list(self) -> tuple[ConfigurationSnapshot, ...]:
        with _SAVE_LOCK:
            self._recover_interrupted_commits()
            try:
                directories = tuple(
                    path
                    for path in self.root.iterdir()
                    if path.is_dir() and not path.name.startswith(".")
                )
            except FileNotFoundError:
                directories = ()
            except OSError as error:
                logger.warning("无法列出配置快照目录 %s: %s", self.root, error)
                return ()

            snapshots: list[ConfigurationSnapshot] = []
            for directory in directories:
                snapshot = self._read_snapshot(directory)
                if snapshot is not None:
                    snapshots.append(snapshot)
            snapshots.sort(key=lambda item: item.saved_at, reverse=True)
            if self.bundled_mock_config is not None and not any(
                item.display_name.casefold() == "mock" for item in snapshots
            ) and self.bundled_mock_config.is_file():
                template = self.bundled_mock_config
                snapshots.append(
                    ConfigurationSnapshot(
                        display_name="Mock",
                        directory=template.parent,
                        configuration_path=template,
                        metadata_path=None,
                        saved_at="",
                        is_template=True,
                    )
                )
            return tuple(snapshots)

    # ---- 提交与恢复 ---------------------------------------------------------

    def _archive_before_version_change(
        self,
        existing: ConfigurationSnapshot,
        configuration: Mapping[str, Any],
        moment: datetime,
    ) -> Path | None:
        """版本变化前把既有命名快照复制到 ``.archive/<显示名>_<UTC时间>/``。

        只对同名普通命名快照在既有配置可读且 ``schema_version`` 与待写文档不同
        （或既有配置不可读）时归档；同版本覆盖不产生归档。归档在暂存与提交之前
        完成，失败抛 :class:`ConfigurationBackupError` 并中止，既有快照保持原样、
        不写回新代。归档目录名已存在（同一 UTC 秒与显示名的既有代际）时不覆盖
        既有归档，直接失败关闭；既有快照、既有归档都不改动。归档复制中途失败
        只清理本次新建的归档目录，不触碰既有代际；全部归档保留，不自动清理。
        """
        try:
            existing_document = load_json_object(existing.configuration_path)
        except (OSError, ValueError, TypeError):
            version_changed = True
        else:
            version_changed = (
                existing_document.get("schema_version")
                != configuration.get("schema_version")
            )
        if not version_changed:
            return None

        archive_parent = self.root / _ARCHIVE_DIRECTORY_NAME
        archive_directory = archive_parent / (
            f"{existing.display_name}_{_archive_stamp(moment)}"
        )
        metadata_source = existing.metadata_path
        if metadata_source is None:
            raise ConfigurationBackupError(
                "升级快照前归档原快照失败，已中止保存（原快照未改动）："
                "原快照缺少 metadata.json 位置"
            )
        try:
            archive_parent.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise ConfigurationBackupError(
                "升级快照前归档原快照失败，已中止保存（原快照未改动）："
                f"无法创建归档目录: {error}"
            ) from error
        if archive_directory.exists():
            raise ConfigurationBackupError(
                "升级快照前归档原快照失败，已中止保存（原快照未改动）："
                f"归档目录已存在，拒绝覆盖既有归档: {archive_directory}"
            )
        try:
            archive_directory.mkdir()
        except FileExistsError as error:
            raise ConfigurationBackupError(
                "升级快照前归档原快照失败，已中止保存（原快照未改动）："
                f"归档目录已存在，拒绝覆盖既有归档: {archive_directory}"
            ) from error
        except OSError as error:
            raise ConfigurationBackupError(
                "升级快照前归档原快照失败，已中止保存（原快照未改动）："
                f"无法创建归档目录: {error}"
            ) from error
        try:
            shutil.copy2(
                existing.configuration_path,
                archive_directory / existing.configuration_path.name,
            )
            shutil.copy2(
                metadata_source,
                archive_directory / metadata_source.name,
            )
        except OSError as error:
            shutil.rmtree(archive_directory, ignore_errors=True)
            try:
                archive_parent.rmdir()
            except OSError:
                pass
            raise ConfigurationBackupError(
                "升级快照前归档原快照失败，已中止保存（原快照未改动）："
                f"{archive_directory}: {error}"
            ) from error
        return archive_directory

    def _transient_path(self, directory: Path, kind: str) -> Path:
        return self.root / f".{directory.name}.{kind}-{uuid.uuid4().hex}"

    def _commit_staging(self, staging: Path, directory: Path) -> None:
        """把完整暂存目录提交为目标快照；失败时恢复上一代目录。"""
        if not directory.exists():
            os.replace(staging, directory)
            return

        backup = self._transient_path(directory, "backup")
        os.replace(directory, backup)
        try:
            os.replace(staging, directory)
        except OSError as failure:
            # 新目录没有换上去：把上一代完整快照放回原位，保证用户仍能加载它。
            try:
                os.replace(backup, directory)
            except OSError as restore_failure:
                raise OSError(
                    f"{failure}；恢复上一代配置快照失败: {restore_failure}"
                ) from failure
            raise
        # 新快照已经可见，旧一代的清理失败只记录，不影响本次保存结果。
        try:
            shutil.rmtree(backup)
        except OSError as error:
            logger.warning("无法清理旧配置快照备份 %s: %s", backup, error)

    def _recover_interrupted_commits(self) -> None:
        """恢复进程中断留下的目录交换，并清理未提交的暂存目录。

        恢复规则只依赖目录名，不读取配置内容：

        - 有备份且目标缺失：把备份换回目标（提交前中断）；
        - 有备份且目标存在：目标已经是新快照，删除备用旧代；
        - 只有暂存目录：本次保存没有提交，直接删除。
        """
        try:
            entries = tuple(self.root.iterdir())
        except FileNotFoundError:
            return
        except OSError as error:
            logger.warning("无法检查配置快照目录 %s: %s", self.root, error)
            return

        for entry in entries:
            if not entry.is_dir():
                continue
            if entry.name == _ARCHIVE_DIRECTORY_NAME:
                # 归档副本不是暂存/备份交换目录；恢复逻辑不得删除或换回它。
                continue
            match = _TRANSIENT_DIRECTORY.match(entry.name)
            if match is None:
                continue
            target = self.root / match.group("target")
            kind = match.group("kind")
            if kind == "backup":
                if target.exists():
                    shutil.rmtree(entry, ignore_errors=True)
                    continue
                try:
                    os.replace(entry, target)
                except OSError as error:
                    logger.warning(
                        "无法恢复配置快照备份 %s -> %s: %s", entry, target, error
                    )
                continue
            shutil.rmtree(entry, ignore_errors=True)

    # ---- 读取边界 -----------------------------------------------------------

    def _existing_for_name(self, name: str) -> ConfigurationSnapshot | None:
        matches = [
            snapshot
            for snapshot in self.list()
            if snapshot.display_name == name and not snapshot.is_template
        ]
        return matches[0] if matches else None

    def _read_snapshot(self, directory: Path) -> ConfigurationSnapshot | None:
        metadata_path = directory / _METADATA_FILENAME
        try:
            metadata = load_json_object(metadata_path)
        except (OSError, ValueError, TypeError):
            return None
        if not isinstance(metadata, dict):
            return None
        if metadata.get("schema") != _METADATA_SCHEMA:
            return None
        try:
            name = validate_configuration_name(metadata["display_name"])
            filename = metadata["configuration_file"]
            saved_at = metadata["saved_at"]
        except (KeyError, TypeError, ValueError):
            return None
        if not isinstance(filename, str) or filename != f"{name}.json":
            return None
        if not isinstance(saved_at, str) or not saved_at.strip():
            return None
        configuration_path = directory / filename
        try:
            if not configuration_path.is_file():
                return None
        except OSError:
            return None
        layout = _clean_rack_slots(metadata.get("rack_slots"))
        return ConfigurationSnapshot(
            display_name=name,
            directory=directory,
            configuration_path=configuration_path,
            metadata_path=metadata_path,
            saved_at=saved_at,
            rack_slots=layout or None,
        )

    def _require_configuration_path(self, path: PathLike) -> Path:
        candidate = Path(path).expanduser().resolve()
        if (
            self.bundled_mock_config is not None
            and candidate == self.bundled_mock_config
            and candidate.is_file()
        ):
            return candidate
        root = self.root.resolve()
        try:
            relative = candidate.relative_to(root)
        except ValueError as error:
            raise ValueError("配置快照路径必须位于配置快照目录内") from error
        # 只允许 configurations/<snapshot>/<name>.json，不能加载 metadata 或嵌套文件。
        if relative.parts[0] == _ARCHIVE_DIRECTORY_NAME:
            raise ValueError("配置快照归档副本不能作为快照加载")
        if len(relative.parts) != 2 or candidate.name == _METADATA_FILENAME:
            raise ValueError("配置快照路径必须是快照目录中的直接配置文件")
        if candidate.suffix.lower() != ".json":
            raise ValueError("配置快照必须是 JSON 文件")
        # 目录里的任意 JSON 不是“快照”：必须由 metadata.json 登记，且登记的文件名
        # 与用户选择的路径完全一致，否则手放进快照目录的文件也能被加载。
        snapshot = self._read_snapshot(candidate.parent)
        if snapshot is None:
            raise ValueError("配置快照未登记或已损坏，无法加载")
        if snapshot.configuration_path.resolve() != candidate:
            raise ValueError("配置快照路径与登记信息不一致")
        if not candidate.is_file():
            raise FileNotFoundError(f"配置快照不存在: {candidate}")
        return candidate


__all__ = ["FileConfigurationSnapshotRepository"]
