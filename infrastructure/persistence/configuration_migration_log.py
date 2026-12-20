"""配置迁移审计事件的独立 JSON 追加日志适配器。

路径由构造参数注入；不引用根配置路径，不提供根配置或命名快照写入口，也不
复用运行操作日志。文件不存在视为空日志；已有文件必须是带 ``events`` 数组的
JSON 对象，原顶层字段原样保留，仅把新事件追加到数组末尾。读取、序列化或原子
写失败原样抛出且旧文件字节保持不变。全部事件保留、不自动清理；并发追加由
调用方串行化。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

from application.dto.configuration_migration import (
    CONFIGURATION_MIGRATION_AUDIT_SCHEMA,
    ConfigurationMigrationAuditEvent,
)
from application.ports.types import PathLike
from infrastructure.filesystem.atomic_json import read_json, write_json_atomic


class FileConfigurationMigrationAuditLog:
    """把迁移审计事件追加到注入路径的独立 JSON 日志。"""

    def __init__(self, path: PathLike) -> None:
        self._path = Path(path)

    def record_event(self, event: ConfigurationMigrationAuditEvent) -> None:
        """追加一条审计事件；只传位置参数给原子写入原语以沿用默认格式。"""
        if not isinstance(event, ConfigurationMigrationAuditEvent):
            raise TypeError(
                "迁移审计日志只接受 ConfigurationMigrationAuditEvent"
            )
        try:
            document = read_json(self._path)
        except FileNotFoundError:
            document = {
                "schema": CONFIGURATION_MIGRATION_AUDIT_SCHEMA,
                "events": [],
            }
        if not isinstance(document, dict):
            raise ValueError("配置迁移审计日志必须是 JSON 对象")
        if "events" not in document:
            raise ValueError("配置迁移审计日志缺少 events 数组")
        events = document["events"]
        if not isinstance(events, list):
            raise ValueError("配置迁移审计日志的 events 必须是数组")
        payload: Dict[str, Any] = dict(document)
        payload["events"] = [*events, event.to_dict()]
        write_json_atomic(self._path, payload)


__all__ = ["FileConfigurationMigrationAuditLog"]
