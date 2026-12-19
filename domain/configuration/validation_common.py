"""配置校验模块共用的基础校验 helper 与版本判定。

归属：domain。只依赖标准库与同包的类型/模型模块，不读写文件，
不导入基础设施、VISA 或 Qt。
"""

from __future__ import annotations

import math
from typing import Any, List, Mapping, Optional, Tuple, Union

from domain.configuration.mapping import RunResourceMapping
from domain.configuration.plan import TestPlan
from domain.configuration.power import (
    MAX_SETTLE_DELAY_S,
    PLACEHOLDER_VALUES,
)
from domain.configuration.versions import (
    READABLE_SCHEMA_VERSIONS,
    SUPPORTED_SCHEMA_VERSION,
)


def validate_settle_delay_seconds(value: Any) -> float:
    """校验显式配置的稳定时间，并以秒为单位返回。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"必须是秒数，收到 {type(value).__name__}")
    if not 0 <= value <= MAX_SETTLE_DELAY_S:
        raise ValueError(f"必须在 0 与 {MAX_SETTLE_DELAY_S:g} 秒之间，收到 {value!r}")
    return float(value)


def _as_test_plan(value: Union[TestPlan, Mapping[str, Any]]) -> TestPlan:
    return value if isinstance(value, TestPlan) else TestPlan.from_dict(value)


def _as_run_mapping(value: Union[RunResourceMapping, Mapping[str, Any]]) -> RunResourceMapping:
    return value if isinstance(value, RunResourceMapping) else RunResourceMapping.from_dict(value)


def _version_tuple(value: str) -> Optional[Tuple[int, ...]]:
    """把 ``"1.3"`` / ``"2.0"`` 这类点分数字串解析成可比较的整数元组。"""
    parts = value.split(".")
    if not parts or any(not part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def _validate_version(value: Any, path: str, error: Any) -> None:
    if value in READABLE_SCHEMA_VERSIONS:
        return
    if isinstance(value, str):
        parsed = _version_tuple(value)
        supported = _version_tuple(SUPPORTED_SCHEMA_VERSION)
        if parsed is not None and supported is not None and parsed > supported:
            error(
                path,
                f"配置由更新版本写入（{value}），请升级程序；"
                f"当前支持 {SUPPORTED_SCHEMA_VERSION}",
            )
            return
    expected = " 或 ".join(READABLE_SCHEMA_VERSIONS)
    error(path, f"schema_version 必须是 {expected}，收到 {value!r}")


def _validate_route_shape(
    value: Any,
    path: str,
    error: Any,
    *,
    allowed_extra: frozenset[str] = frozenset(),
) -> Optional[tuple[str, str]]:
    """校验一条两段路由（``{supply_id, channel}``），返回去空白后的路由。

    ``allowed_extra`` 只给 ``channel_settings`` 用：那里的元素是“路由两段平铺 + 参数”，
    允许的额外字段就是 :data:`CHANNEL_SETTING_FIELDS` 里的参数。纯路由（计划序列、
    漏极引用）仍不接受额外键，``channel_settings`` 也不接受 ``role`` / ``connection``
    或任何未知字段。
    """
    if value is None:
        return None
    if not isinstance(value, Mapping):
        error(path, "供电路由必须是 {supply_id, channel} 对象")
        return None
    unknown = {
        key
        for key in value
        if key not in {"supply_id", "channel"} and key not in allowed_extra
    }
    if unknown:
        error(
            path,
            "供电路由不能包含额外字段: "
            + "、".join(sorted(str(key) for key in unknown)),
        )
        return None
    supply_id = value.get("supply_id")
    channel = value.get("channel")
    if (
        not isinstance(supply_id, str)
        or not supply_id.strip()
        or "/" in supply_id
        or not isinstance(channel, str)
        or not channel.strip()
        or "/" in channel
    ):
        error(path, "供电路由必须是非空且不含 '/' 的 supply_id 与 channel")
        return None
    return supply_id.strip(), channel.strip()


def _finite_list(values: List[Any], path: str, error: Any, *, positive: bool = False) -> None:
    for index, value in enumerate(values):
        _number(value, f"{path}[{index}]", error, positive=positive)


def _is_finite_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _number(value: Any, path: str, error: Any, *, positive: bool = False, non_negative: bool = False) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        error(path, "必须是有限数值")
        return None
    parsed = float(value)
    if positive and parsed <= 0:
        error(path, "必须大于 0")
    if non_negative and parsed < 0:
        error(path, "必须大于或等于 0")
    return parsed


def _optional_number(value: Any, path: str, error: Any, *, positive: bool = False, non_negative: bool = False) -> Optional[float]:
    """Validate an optional numeric field without treating omission as zero."""
    if value is None:
        return None
    return _number(value, path, error, positive=positive, non_negative=non_negative)


def _validate_driver_mode(
    enabled: Any,
    channels: Any,
    error: Any,
    *,
    path: str = "driver_mode.power_channels",
) -> None:
    """校验驱放测试模式与驱动通道是否一致。

    关闭驱放测试模式时不得配置驱动功放通道。开启时通道可有可无：通道为空表示驱放
    自带供电（本系统不控制其电源），通道非空表示由本机直流电源供电。判据只有一份。
    """
    if enabled is not True and channels:
        error(path, "驱放测试模式关闭时不能配置驱动功放通道")


def _required_text(value: Any, path: str, error: Any) -> bool:
    if not isinstance(value, str) or not value.strip() or value.strip() in PLACEHOLDER_VALUES:
        error(path, "必须填写非空实际值")
        return False
    return True
