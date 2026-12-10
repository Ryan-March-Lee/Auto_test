"""instrument 包内的轻量日志策略。

模块 logger 统一挂在 ``pa_auto_test`` 下，并保留完整模块路径。这里只依赖
标准库 ``logging``：在 app/infrastructure 完成日志初始化前，为专用根 logger
添加一个幂等的 ``NullHandler``，避免记录触发 ``logging.lastResort`` 或泄漏到
root logger。文件 handler、级别、格式化与脱敏仍由 infrastructure/app 管理。
"""

from __future__ import annotations

import logging


ROOT_LOGGER_NAME = "pa_auto_test"
_NULL_HANDLER_ATTRIBUTE = "_pa_auto_test_null_handler"


def _ensure_null_handler(logger: logging.Logger) -> None:
    # 专用 logger 树永不向宿主 root 传播。即使基础设施已安装 NullHandler，
    # 也必须补齐这一不变量，否则初始化顺序会决定日志是否绕过脱敏 formatter。
    logger.propagate = False
    if getattr(logger, _NULL_HANDLER_ATTRIBUTE, False):
        return
    logger.addHandler(logging.NullHandler())
    setattr(logger, _NULL_HANDLER_ATTRIBUTE, True)


def get_logger(name: str | None = None) -> logging.Logger:
    """返回挂在专用 ``pa_auto_test`` logger 下的模块 logger。"""
    root_logger = logging.getLogger(ROOT_LOGGER_NAME)
    _ensure_null_handler(root_logger)
    if not name or name == ROOT_LOGGER_NAME:
        return root_logger
    if name.startswith(f"{ROOT_LOGGER_NAME}."):
        return logging.getLogger(name)
    return logging.getLogger(f"{ROOT_LOGGER_NAME}.{name}")


__all__ = ["ROOT_LOGGER_NAME", "get_logger"]
