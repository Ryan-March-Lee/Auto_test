"""配置迁移审计记录的 application 端口。

迁移执行用例只依赖本协议把结果追加到独立审计存储；具体持久化实现由组合根
注入，application 不反向依赖 infrastructure。适配器写入失败必须原样抛出，
由执行用例按审计失败的部分成功语义处理，端口与适配器都不吞异常。
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from application.dto.configuration_migration import (
    ConfigurationMigrationAuditEvent,
)


@runtime_checkable
class ConfigurationMigrationAuditPort(Protocol):
    """配置迁移审计事件追加契约。"""

    def record_event(self, event: ConfigurationMigrationAuditEvent) -> None:
        """追加一条不可变迁移审计事件；失败原样抛出，不吞异常。"""
        ...


__all__ = ["ConfigurationMigrationAuditPort"]
