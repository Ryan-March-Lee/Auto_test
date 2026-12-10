"""把基础设施仪器发现适配为电源恢复消费的窄扫描契约。"""

from __future__ import annotations

from collections.abc import Callable

from instrument.recovery_scanning import RecoveryScanDevice, RecoveryScanResult, RecoveryScanner

from .instrument_discovery import InstrumentScanner


class RecoveryScannerAdapter:
    """保留原始发现结果中的重复身份，不引入设备表或 UI 状态。"""

    def __init__(self) -> None:
        self._scanner = InstrumentScanner(timeout_s=0.25, max_workers=64)

    def scan(
        self,
        subnet: str,
        *,
        progress: Callable[[int, int], None],
    ) -> RecoveryScanResult:
        result = self._scanner.scan(subnet, progress=progress, resolve_duplicates=False)
        return RecoveryScanResult(
            tuple(
                RecoveryScanDevice(device.ip, device.visa_address, device.identity)
                for device in result.devices
            )
        )


def create_recovery_scanner() -> RecoveryScanner:
    """组合根注入的扫描器工厂。"""
    return RecoveryScannerAdapter()
