"""最小的 Qt-only 单任务执行器。

取消只作废结果提交，不中断已经开始的文件读取或写盘。shutdown 有界等待；
超时后保留线程引用，调用方可释放任务后重试。绝不强制终止 QThread。
"""

from __future__ import annotations

from typing import Callable
from functools import partial

from PySide6.QtCore import QObject, QThread, Qt, Signal, Slot


class _TaskThread(QThread):
    succeeded = Signal(object)
    failed = Signal(object)

    def __init__(self, work: Callable[[], object]):
        super().__init__()
        self._work = work

    def run(self) -> None:
        try:
            result = self._work()
        except Exception as error:  # noqa: BLE001 - 后台任务边界须交付所有普通异常
            # 线程是隔离边界：端口或转换器的普通失败必须交给 GUI 错误回调，
            # 不能从 QThread.run() 逸出而丢失失败原因。BaseException 仍原样传播。
            self.failed.emit(error)
        else:
            self.succeeded.emit(result)


class BackgroundTaskRunner(QObject):
    """一次只接受一个任务；generation 与线程身份共同拒绝迟到回调。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._thread: _TaskThread | None = None
        self._callbacks: dict[
            _TaskThread, tuple[Callable, Callable | None, Callable | None]
        ] = {}
        self._generation = 0
        self._shutdown = False

    @property
    def busy(self) -> bool:
        return self._thread is not None

    def submit(
        self,
        work: Callable[[], object],
        on_success: Callable[[object], None],
        on_error: Callable[[Exception], None] | None = None,
        on_finished: Callable[[], None] | None = None,
    ) -> int | None:
        """提交任务；忙碌或已 shutdown 时拒绝，返回 None，否则返回 generation。"""
        if self.busy or self._shutdown:
            return None
        self._generation += 1
        generation = self._generation
        thread = _TaskThread(work)
        thread.generation = generation
        self._thread = thread
        self._callbacks[thread] = (on_success, on_error, on_finished)
        # 显式 queued 到 runner 所属 GUI 线程，不依赖发送线程/接收线程的隐式规则。
        thread.succeeded.connect(
            partial(self._deliver_success, thread), Qt.QueuedConnection
        )
        thread.failed.connect(
            partial(self._deliver_error, thread), Qt.QueuedConnection
        )
        thread.finished.connect(
            partial(self._thread_finished, thread), Qt.QueuedConnection
        )
        try:
            thread.start()
        except RuntimeError:
            self._cleanup(thread)
            if on_finished is not None:
                on_finished()
            return None
        return generation

    def cancel(self) -> None:
        """作废当前及后续结果回调；不等待、不中断线程。"""
        self._generation += 1

    def shutdown(self, timeout_ms: int = 2000) -> bool:
        """停止接收任务并有界等待；超时保留全部引用，供重试。"""
        self._shutdown = True
        self.cancel()
        thread = self._thread
        if thread is None:
            return True
        if not thread.wait(timeout_ms):
            return False
        self._cleanup(thread)
        return True

    @Slot(object, object)
    def _deliver_success(self, thread: _TaskThread, value) -> None:
        if not self._is_current(thread):
            return
        callback, _, _ = self._callbacks[thread]
        callback(value)

    @Slot(object, object)
    def _deliver_error(self, thread: _TaskThread, error) -> None:
        if not self._is_current(thread):
            return
        _, callback, _ = self._callbacks[thread]
        if callback is not None:
            callback(error)

    @Slot(object)
    def _thread_finished(self, thread: _TaskThread) -> None:
        if self._shutdown:
            # shutdown 超时后由调用方重试并清理，期间不交付任何生命周期回调。
            return
        if thread is not self._thread:
            return
        _, _, callback = self._callbacks[thread]
        try:
            # 先释放执行器，finished 回调可安全提交下一个任务。
            self._cleanup(thread)
        finally:
            if callback is not None:
                callback()

    def _is_current(self, thread: _TaskThread) -> bool:
        # generation 保存在线程上，避免把身份校验挪到 worker 线程执行。
        return (
            thread is self._thread
            and getattr(thread, "generation", None) == self._generation
        )

    def _cleanup(self, thread: _TaskThread) -> None:
        if thread is not self._thread:
            return
        self._thread = None
        self._callbacks.pop(thread, None)
        thread.deleteLater()


__all__ = ["BackgroundTaskRunner"]
