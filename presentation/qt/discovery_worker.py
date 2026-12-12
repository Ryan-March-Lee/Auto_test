"""设备发现的后台扫描线程：``DiscoveryWorker``。

流程位置：Widgets 的 :class:`presentation.qt.instrument_discovery_panel.InstrumentDiscoveryPanel`
与 QML 的 ``quick/discovery_session.py`` 发起一次查找时都启动同一个 ``DiscoveryWorker``，
只把结果与失败上报给各自的界面。扫描实现由 ``scanner_factory(mode)`` 注入，因此离线测试
与现场扫描共用同一套线程逻辑。

边界：

- 只导入 QtCore 的 ``QThread``/``Signal``：worker 模块不导入 ``QWidget``，也不导入任何一个
  面板或页面宿主，QML 独立路径因此可以直接用它。
- 线程不触碰界面：``progress``/``completed``/``failed``/``cancelled`` 四个信号抛出后由消费者
  处理，锁屏尺寸、卡片可见性与流程阶段仍留在各自的界面侧。
- ``token`` 是这一次查找的代次（由发起方递增），随 worker 一起保存；结果迟到时由消费者按
  它判断“这份结论是不是已经作废的扫描发来的”，worker 自己不做过滤。
- 取消标记在构造时创建并交给扫描器，即使取消发生在扫描开始之前也不会丢失。
"""

from __future__ import annotations

import threading
from typing import Any, Callable

from PySide6.QtCore import QThread, Signal

from application.ports.device_discovery import DeviceDiscoveryError


class DiscoveryWorker(QThread):
    """在后台线程执行一次扫描；只上报结果与失败，不触碰界面。

    ``token`` 是这一次查找的代次（由面板递增）：结果迟到时面板按它判断“这份结论
    是不是已经作废的扫描发来的”，从而不会把旧结果重新画回页面。
    """

    progress = Signal(int, int)
    completed = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(
        self,
        scanner_factory: Callable[[str], Any],
        subnet: str,
        mode: str,
        parent: Any = None,
        *,
        token: int = 0,
    ) -> None:
        super().__init__(parent)
        self.scanner_factory = scanner_factory
        self.subnet = subnet
        self.mode = mode
        self.token = int(token)
        self.scanner: Any = None
        # 取消标记在构造时创建并交给扫描器：即使取消发生在扫描开始之前也不会丢失。
        self.cancel_event = threading.Event()

    def run(self) -> None:
        try:
            scanner = self.scanner_factory(self.mode)
        except (DeviceDiscoveryError, OSError, ValueError) as error:
            self.failed.emit(f"无法开始扫描: {error}")
            return
        scanner.set_cancel_event(self.cancel_event)
        if self.isInterruptionRequested():
            self.cancel_event.set()
        self.scanner = scanner
        if self.cancel_event.is_set():
            # 取消可能早于线程真正跑起来：只置事件不够，扫描器也要收到“别扫了”。
            # 迟到的结果仍由面板按代次丢弃，这里只是让线程更快收尾。
            scanner.request_cancel()
        try:
            result = scanner.scan(
                self.subnet,
                progress=lambda done, total: self.progress.emit(int(done), int(total)),
            )
        except DeviceDiscoveryError as error:
            self.failed.emit(str(error))
            return
        except (OSError, ValueError, RuntimeError) as error:
            # 扫描失败也必须回到界面：否则按钮一直停在“正在扫描”，用户无法重试。
            self.failed.emit(f"扫描失败: {error}")
            return
        if self.cancel_event.is_set() or self.isInterruptionRequested():
            self.cancelled.emit()
            return
        self.completed.emit(result)


__all__ = ["DiscoveryWorker"]
