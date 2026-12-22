"""断点续测安全门端口（S1.1 首次定型）。

只有用户显式点击“继续测量”后，应用层才可调用本端口执行续测前检查；只读发现、
浏览和加载路径不得调用本端口，也不得触发上电、射频输出或自动续测。通过检查后
仍须按安全顺序重新初始化仪器、设置安全起始功率并等待稳定，不得直接恢复中断前
的射频输出功率。
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from application.dto.resume import (
    ResumeSafetyCheckRequest,
    ResumeSafetyCheckResult,
)


class ResumeSafetyCheckError(RuntimeError):
    """安全门检查自身失败；必须保留存档并阻止续测。"""

    def __init__(
        self,
        message: str,
        *,
        stage_task_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.stage_task_id = stage_task_id


@runtime_checkable
class ResumeSafetyCheckPort(Protocol):
    """续测前检查端口；实现必须仅由显式继续触发，不得自动续测。"""

    def check(self, request: ResumeSafetyCheckRequest) -> ResumeSafetyCheckResult:
        """核对任务条件、设备安全状态、配置/校准一致性与保护清除情况。"""


__all__ = ["ResumeSafetyCheckError", "ResumeSafetyCheckPort"]
