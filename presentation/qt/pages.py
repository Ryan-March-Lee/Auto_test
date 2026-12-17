"""旧页面构造上下文的临时残留，供后续边界收口核对。

Widgets 页面注册表、页面协议与构造工厂已随 PG-05 H11 退役；本模块仅保留
``PageContext`` 数据类，等待最终边界清理移除。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class PageContext:
    """页面构造所需的窄组合接口（已无生产消费者）。"""

    controller: Any
    config_path_provider: Callable[[], str]
    run_provider: Callable[[], Any]
    driver_mode_provider: Callable[[], bool]
    connection_dialog_factory: Callable[[str, Any], Any]
    plot_widget_factory: Callable[[Any], Any]
    log_callback: Callable[[str], Any]
    error_callback: Callable[[str], Any]
    archival_location_provider: Callable[[str, str | None], str | None]
    archival_run_id_provider: Callable[[], str | None]
    driver_realtime_data_callback: Callable[[Any], Any]
    amplifier_realtime_data_callback: Callable[[Any], Any]
    clear_realtime_callback: Callable[[], Any]


__all__ = ["PageContext"]
