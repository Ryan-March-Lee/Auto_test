"""SCPI transport adapter for an already opened VISA resource."""

from __future__ import annotations

from typing import Any
import math

from pyvisa import constants, errors

from .scpi_transport import (
    ScpiTransportError,
    ScpiTransportTimeoutError,
    _command_summary,
    _validate_command,
)
from application.errors import is_recorder_failure, mark_recorder_failure

_RESOURCE_FAILURE_TYPES = (
    errors.VisaIOError,
    errors.InvalidSession,
    TimeoutError,
    ConnectionError,
)


class VisaScpiTransport:
    """Translate a VISA resource into the small :class:`ScpiTransport` API.

    Resource ownership stays here: the caller supplies the resource and this
    adapter closes it once per confirmed release.  A failed close remains
    retryable, while ordinary operations are rejected until that retry succeeds.
    It deliberately does not create a VISA ResourceManager, which keeps driver
    and unit tests hardware-independent.
    """

    def __init__(self, resource: Any, *, timeout_s: float = 5.0, recorder: Any = None) -> None:
        if not math.isfinite(float(timeout_s)) or timeout_s <= 0:
            raise ValueError("timeout_s 必须是有限正数")
        self.resource = resource
        self.recorder = recorder
        self.timeout_s = float(timeout_s)
        self.closed = False
        self.close_count = 0
        self._close_attempted = False
        try:
            self.resource.timeout = _timeout_ms(self.timeout_s)
        except Exception as exc:
            raise ScpiTransportError(
                "无法配置 VISA 超时",
                operation="configure_timeout",
                original_error=exc,
            ) from exc

    def write(self, command: str) -> None:
        command = _validate_command(command)
        self._ensure_open()
        try:
            self.resource.write(command)
        except _RESOURCE_FAILURE_TYPES as exc:
            raise _translate_error(exc, command, "write") from exc
        if self.recorder is not None:
            try:
                # 命令已经写出；recorder 是本地观察者，其失败不得被视为链路故障或重发命令。
                self.recorder("write", command)
            except Exception as exc:
                mark_recorder_failure(exc)
                raise

    def set_timeout_s(self, timeout_s: float) -> None:
        timeout_s = float(timeout_s)
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("timeout_s 必须是有限正数")
        if self.closed:
            raise ScpiTransportError("SCPI transport 已关闭", operation="transport")
        # 关闭重试仍需要设置超时；这不是普通读写，不把未确认关闭误当作可用连接。
        try:
            self.resource.timeout = _timeout_ms(timeout_s)
        except Exception as exc:
            raise ScpiTransportError(
                "无法配置 VISA 超时",
                operation="configure_timeout",
                original_error=exc,
            ) from exc
        self.timeout_s = timeout_s

    def query(self, command: str) -> str:
        command = _validate_command(command)
        self._ensure_open()
        try:
            response = self.resource.query(command)
        except _RESOURCE_FAILURE_TYPES as exc:
            raise _translate_error(exc, command, "query") from exc
        if not isinstance(response, str):
            raise ScpiTransportError(
                "SCPI 查询响应必须是字符串",
                operation="query",
                command=command,
            )
        if self.recorder is not None:
            reported = response.strip()
            try:
                self.recorder("query", command, reported)
            except Exception as exc:
                mark_recorder_failure(exc)
                raise
        return response

    def close(self) -> None:
        if self.closed:
            return
        self._close_attempted = True
        self.close_count += 1
        try:
            self.resource.close()
        except Exception as exc:
            raise _translate_close_error(exc) from exc
        self.closed = True

    def _ensure_open(self) -> None:
        if self.closed or self._close_attempted:
            raise ScpiTransportError("SCPI transport 已关闭或关闭未确认", operation="transport")


def is_scpi_recorder_failure(error: BaseException) -> bool:
    return is_recorder_failure(error)


def is_visa_transfer_failure(error: ScpiTransportError) -> bool:
    if is_recorder_failure(error):
        return False
    if error.operation == "configure_timeout":
        # 初始化/timeout 配置保持原分类：generic OSError 仍属于连接配置失败。
        return isinstance(error, ScpiTransportTimeoutError) or isinstance(
            error.original_error, (errors.VisaIOError, errors.InvalidSession, OSError)
        )
    return error.operation in {"query", "write"} and (
        isinstance(error, ScpiTransportTimeoutError)
        or isinstance(error.original_error, _RESOURCE_FAILURE_TYPES)
    )


def _is_timeout_error(error: Exception) -> bool:
    if isinstance(error, errors.VisaIOError):
        return getattr(error, "error_code", None) == constants.StatusCode.error_timeout
    return isinstance(error, TimeoutError)


def _translate_error(error: Exception, command: str, operation: str) -> ScpiTransportError:
    if _is_timeout_error(error):
        return ScpiTransportTimeoutError(
            f"SCPI 操作超时: {_command_summary(command)}",
            operation=operation,
            command=command,
            original_error=error,
        )
    return ScpiTransportError(
        f"SCPI 通信失败: {_command_summary(command)}",
        operation=operation,
        command=command,
        original_error=error,
    )


def _translate_close_error(error: Exception) -> ScpiTransportError:
    """保留资源关闭的既有分类：按状态码、类型或消息识别超时并可重试。"""
    if getattr(error, "error_code", None) == constants.StatusCode.error_timeout:
        return ScpiTransportTimeoutError(
            "SCPI 操作超时: close",
            operation="close",
            command="close",
            original_error=error,
        )
    text = str(error).lower()
    if isinstance(error, TimeoutError) or "timeout" in text or "timed out" in text:
        return ScpiTransportTimeoutError(
            "SCPI 操作超时: close",
            operation="close",
            command="close",
            original_error=error,
        )
    return ScpiTransportError(
        "SCPI 通信失败: close",
        operation="close",
        command="close",
        original_error=error,
    )


def _timeout_ms(timeout_s: float) -> int:
    return max(1, int(timeout_s * 1000))
