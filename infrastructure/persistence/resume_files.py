"""续测 SQLite 库在运行容器内的文件边界（S1.2 首次创建）。

本模块只处理文件系统与字节：

- 运行目录内共置一个续测库 ``resume.sqlite3``；WAL/SHM/journal 等伴随文件按库路径
  推导，便于备份、封存与删除协调（真正的删除协议仍由既有运行删除入口负责）。
- 冻结配置/校准正文由调用方给出字节；本模块提供从文件一次性读取、构建阶段配置
  文档和规范 JSON 字节摘要的边界函数，不依赖原始来源文件继续存在。
- 备份使用 SQLite 在线备份 API，得到一致的单文件副本；不修改源库。

连接、日志模式与同步策略不属于本模块，由 ``SqliteResumeStore`` 的注入参数决定。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Mapping, Union

from application.dto.resume import FrozenDocument, FrozenDocumentKind
from infrastructure.filesystem.atomic_json import open_binary_atomic


PathLike = Union[str, Path]

RESUME_STORE_FILENAME = "resume.sqlite3"
RESUME_COMPANION_SUFFIXES: tuple[str, ...] = ("-wal", "-shm", "-journal")
STAGE_CONFIG_DOCUMENT_SCHEMA_VERSION = "stage-config/1.0"


def resume_store_path(run_directory: PathLike) -> Path:
    """返回运行目录内共置续测库的绝对布局路径（不创建文件）。"""
    return Path(run_directory) / RESUME_STORE_FILENAME


def resume_companion_paths(database_path: PathLike) -> tuple[Path, ...]:
    """按库路径推导可能存在的伴随文件路径；只推导，不判断存在性。"""
    base = Path(database_path)
    return tuple(Path(f"{base}{suffix}") for suffix in RESUME_COMPANION_SUFFIXES)


def resume_files_present(run_directory: PathLike) -> tuple[Path, ...]:
    """返回运行目录内当前存在的续测库与伴随文件（只读列举）。"""
    main = resume_store_path(run_directory)
    candidates = (main, *resume_companion_paths(main))
    return tuple(path for path in candidates if path.exists())


def canonical_json_bytes(payload: Any) -> bytes:
    """按全局不变量生成规范 JSON 字节（UTF-8、紧凑、键有序、禁止 NaN）。"""
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def sha256_bytes(body: bytes) -> str:
    """返回原始字节的 64 位小写十六进制 SHA-256。"""
    if not isinstance(body, bytes):
        raise TypeError("body 必须是 bytes")
    return hashlib.sha256(body).hexdigest()


def build_stage_config_document_body(
    run_config: Mapping[str, Any],
    hardware_config: Mapping[str, Any],
) -> bytes:
    """构建阶段任务冻结配置正文（运行配置 + 硬件装配快照的规范 JSON）。"""
    if not isinstance(run_config, Mapping):
        raise TypeError("run_config 必须是配置映射")
    if not isinstance(hardware_config, Mapping):
        raise TypeError("hardware_config 必须是配置映射")
    return canonical_json_bytes(
        {
            "schema_version": STAGE_CONFIG_DOCUMENT_SCHEMA_VERSION,
            "run_config": dict(run_config),
            "hardware_config": dict(hardware_config),
        }
    )


def read_frozen_document_from_file(
    stage_task_id: str,
    kind: FrozenDocumentKind,
    path: PathLike,
    *,
    schema_version: str,
) -> FrozenDocument:
    """单次读取来源文件字节并构造冻结正文；来源路径只登记不依赖。"""
    source = Path(path)
    body = source.read_bytes()
    return FrozenDocument(
        stage_task_id=stage_task_id,
        kind=kind,
        schema_version=schema_version,
        body=body,
        source_path=str(source),
    )


def write_frozen_bytes_snapshot(
    destination: PathLike,
    body: bytes,
    *,
    allowed_root: PathLike,
    overwrite: bool = False,
) -> Path:
    """把冻结原始字节原子写入运行容器内的受控路径，拒绝越界与静默覆盖。"""
    if not isinstance(body, bytes):
        raise TypeError("body 必须是 bytes")
    target = Path(destination)
    root = Path(allowed_root).expanduser().resolve()
    parent = target.parent.resolve()
    if parent != root and root not in parent.parents:
        raise ValueError(f"冻结快照目标越出运行容器受控根: {target}")
    if target.is_symlink():
        raise ValueError(f"冻结快照目标不能是链接: {target}")
    if target.exists() and not overwrite:
        raise FileExistsError(f"冻结快照已存在，不允许覆盖: {target}")
    parent.mkdir(parents=True, exist_ok=True)
    with open_binary_atomic(target) as handle:
        handle.write(body)
    return target


def read_verified_bytes_snapshot(
    path: PathLike,
    *,
    expected_sha256: str,
    expected_size_bytes: int,
    allowed_root: PathLike,
) -> bytes:
    """只读校验冻结字节快照：受控根内、普通文件、SHA-256 与大小均匹配。"""
    target = Path(path)
    root = Path(allowed_root).expanduser().resolve()
    if target.is_symlink():
        raise ValueError(f"冻结快照不能是链接: {target}")
    resolved = target.resolve()
    if resolved.parent != root and root not in resolved.parents:
        raise ValueError(f"冻结快照越出运行容器受控根: {target}")
    if not resolved.is_file():
        raise FileNotFoundError(f"冻结快照不存在或不是普通文件: {target}")
    body = resolved.read_bytes()
    if len(body) != int(expected_size_bytes):
        raise ValueError(f"冻结快照大小与登记不一致: {target}")
    if sha256_bytes(body) != expected_sha256:
        raise ValueError(f"冻结快照 SHA-256 与登记不一致: {target}")
    return body


def backup_resume_database(source_path: PathLike, destination_path: PathLike) -> Path:
    """用 SQLite 在线备份得到一致副本，返回写入后的目标路径。

    目标已存在时拒绝覆盖；源库不存在或不是可读 SQLite 库时直接失败。
    """
    source = Path(source_path)
    destination = Path(destination_path)
    if not source.is_file():
        raise FileNotFoundError(f"续测库不存在: {source}")
    if destination.exists():
        raise FileExistsError(f"备份目标已存在，不允许覆盖: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    source_connection = sqlite3.connect(str(source))
    target_connection = sqlite3.connect(str(destination))
    try:
        source_connection.backup(target_connection)
    finally:
        target_connection.close()
        source_connection.close()
    return destination


__all__ = [
    "RESUME_COMPANION_SUFFIXES",
    "RESUME_STORE_FILENAME",
    "STAGE_CONFIG_DOCUMENT_SCHEMA_VERSION",
    "backup_resume_database",
    "build_stage_config_document_body",
    "canonical_json_bytes",
    "read_frozen_document_from_file",
    "read_verified_bytes_snapshot",
    "resume_companion_paths",
    "resume_files_present",
    "resume_store_path",
    "sha256_bytes",
    "write_frozen_bytes_snapshot",
]
