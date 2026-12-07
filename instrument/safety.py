"""设备安全动作和资源所有权边界。"""

from __future__ import annotations

import inspect

from application.errors import CleanupError, cause_of


class InstrumentSafetyError(CleanupError):
    """设备安全清理失败；``failures`` 逐项记录失败动作。"""


def close_accepts_safety_flags(close: object) -> bool:
    """判断 ``close`` 回调是否接受 ``rf_safe`` / ``power_safe`` 安全标记。

    安全标记决定连接清理时哪些危险资源必须保留以便现场重试，因此调用形式必须
    通过签名显式判定，且两个标记都必须能以关键字传入；不能依赖“先调用、捕获
    ``TypeError`` 再重试”的猜测方式：
    设备清理内部抛出的 ``TypeError`` 是真实失败，必须原样上报，不能被误判成
    签名不兼容而换成另一种调用形式重试。

    无法内省的 C 扩展或内置可调用对象按端口契约（带安全标记）调用，失败由
    调用方记录为真实清理错误。
    """
    try:
        parameters = inspect.signature(close).parameters
    except (TypeError, ValueError):
        return True
    parameters = tuple(parameters.values())
    positional_only_names = {
        parameter.name
        for parameter in parameters
        if parameter.kind is inspect.Parameter.POSITIONAL_ONLY
    }
    if positional_only_names.intersection(("rf_safe", "power_safe")):
        return False
    if any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters):
        return True
    keyword_names = {
        parameter.name
        for parameter in parameters
        if parameter.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    }
    return {"rf_safe", "power_safe"}.issubset(keyword_names)


def shutdown_instruments(*, rf_off=None, power_off=None, close=None,
                         emergency: bool = False) -> None:
    """兼容入口：委托统一内核执行 RF、供电和连接清理。

    ``close`` 只应关闭本 session 创建并拥有的资源；所有权通过是否传入
    ``close`` 显式表达。动作顺序、失败聚合和 RF 未确认时保留连接的策略均由
    :class:`instrument.flow.safety_shutdown_flow.SafetyShutdownFlow` 决定。
    本入口只在边界把内核异常转换回历史兼容的 ``InstrumentSafetyError``。

    每次调用创建新的 flow，保持本兼容入口无跨调用状态；失败后的重试仍会重新
    执行全部动作。``emergency`` 预留给调用方记录策略，当前两种路径都必须先断 RF。
    """
    del emergency
    # 延迟导入避免 instrument.safety -> instrument.flow -> instrument.safety
    # 的初始化环，也不让 session 提前加载 application 清理适配器。
    from .flow.safety_shutdown_flow import SafetyShutdownError, SafetyShutdownFlow

    failure: SafetyShutdownError | None = None
    try:
        SafetyShutdownFlow(rf_off=rf_off, power_off=power_off, close=close).run()
    except SafetyShutdownError as error:
        failure = error
    if failure is not None:
        raise InstrumentSafetyError(
            "设备安全清理存在失败", failure.failures
        ) from cause_of(failure.failures)
