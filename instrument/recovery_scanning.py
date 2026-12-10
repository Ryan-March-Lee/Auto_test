"""电源恢复专用的只读网段扫描契约。

这里只描述恢复所需的候选设备，不暴露线程池、TCP 探测或界面发现模型。
扫描器实现由组合根注入；恢复服务不默认回退到任何具体扫描器。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from domain.instruments.models import InstrumentIdentity


@dataclass(frozen=True)
class RecoveryScanDevice:
    """扫描发现的候选设备；身份仍须由恢复服务完整匹配并VISA复核。"""

    ip: str
    visa_address: str
    identity: InstrumentIdentity | None


@dataclass(frozen=True)
class RecoveryScanResult:
    """一次网段扫描的候选设备集合。"""

    devices: tuple[RecoveryScanDevice, ...]


@runtime_checkable
class RecoveryScanner(Protocol):
    """恢复专用扫描器；保留重复身份，歧义由恢复服务拒绝。"""

    def scan(
        self,
        subnet: str,
        *,
        progress: Callable[[int, int], None],
    ) -> RecoveryScanResult:
        """只读扫描网段并通过 ``progress(done, total)`` 报告进度，保留重复身份。"""


@runtime_checkable
class RecoveryScannerFactory(Protocol):
    """每次扫描创建独立扫描器的工厂。"""

    def __call__(self) -> RecoveryScanner:
        ...
