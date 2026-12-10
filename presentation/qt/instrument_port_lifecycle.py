"""仪器端口清理与阶段结算的无状态纯工具。

本模块只解释端口操作的结果：关闭失败、阶段是否可安全复用以及错误如何描述。
它不持有端口引用，不维护未决清单，也不决定运行状态；端口所有权和相应状态转换
仍由 :class:`presentation.qt.application_coordinator.ApplicationCoordinator` 负责。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any


def close_instrument_port(port: Any) -> tuple[BaseException, ...]:
    """关闭仪器端口并返回**未能完成的清理错误**。

    空元组表示已确认释放。设备适配器的 ``close_all()`` 会返回逐项错误而不是保证
    抛出，因此只判断异常会把“RF 未确认关闭 / 电源仍在输出”当成成功，这里必须
    把返回值一并收敛成错误元组；调用方据此决定是否保留端口引用以便重试。
    """
    if port is None:
        return ()
    close_all = getattr(port, "close_all", None)
    if close_all is not None:
        try:
            return _cleanup_errors(close_all(close_rf=True))
        except Exception as failure:  # noqa: BLE001 - 清理异常必须进入记录，不能让界面崩溃
            return (failure,)
    safe_shutdown = getattr(port, "safe_shutdown", None)
    if safe_shutdown is not None:
        try:
            return _cleanup_errors(safe_shutdown())
        except Exception as failure:  # noqa: BLE001 - 同上
            return (failure,)
    # 没有关闭入口：没有已知资源需要释放，但也如实返回“无需释放”。
    return ()


def settle_instrument_stage(port: Any) -> tuple[BaseException, ...] | None:
    """把成功结束的阶段端口带回可复用状态。

    返回空元组表示已确认可以复用；非空元组表示阶段结算失败；``None`` 表示端口
    没有阶段结算入口——无法确认输出已经关闭，调用方必须按完整关闭处理，绝不能把
    “没有报错”当成可以复用。
    """
    if port is None:
        return ()
    end_stage = getattr(port, "end_stage", None)
    if not callable(end_stage):
        return None
    try:
        end_stage()
    except Exception as failure:  # noqa: BLE001 - 结算失败必须进入关闭流程，不能从 Qt 槽抛出
        return (failure,)
    return ()


def _cleanup_errors(result: Any) -> tuple[BaseException, ...]:
    """把 ``close_all()`` 的返回值收敛成错误元组（``None`` 视为无错误）。"""
    if result is None:
        return ()
    if isinstance(result, BaseException):
        return (result,)
    try:
        items = tuple(result)
    except TypeError:
        return (RuntimeError(f"端口关闭返回了无法判定的结果: {result!r}"),)
    errors: list[BaseException] = []
    for item in items:
        if item is None:
            continue
        errors.append(item if isinstance(item, BaseException) else RuntimeError(str(item)))
    return tuple(errors)


def describe_cleanup_errors(errors: Iterable[BaseException]) -> str:
    """把清理错误列表写成一行可读文本，供日志与界面提示使用。"""
    parts = []
    for error in errors:
        detail = str(error)
        parts.append(
            f"{type(error).__name__}: {detail}" if detail else type(error).__name__
        )
    return "；".join(parts)


__all__ = [
    "close_instrument_port",
    "describe_cleanup_errors",
    "settle_instrument_stage",
]
