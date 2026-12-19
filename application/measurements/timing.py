"""测量时序参数：把“打完信号到读数之间等多久”做成现场可配置的一项。

三个阶段的读数都发生在“设置源功率/频率 → 等待 → 读数”之后，等待时间过去是写死的
常量（线损 1 s、驱放与主功放 3 s）。功放的热漂移、电源充放电与频谱仪视频带宽都会
让同一个频点的读数在设置之后仍有缓慢变化，因此这个值应当能按现场调整，而不是让
工程师改代码：

- 配置写在测试计划的 ``other_parameters.settle_delay_s``（秒），缺失时用阶段默认值；
- 只影响等待长度，不改变扫描点、目标网格、进度分母或结果 schema；
- 非法值（负数、非有限数、超过上限）在任何仪器动作之前失败，不会带着“等半小时才
  读一次”的配置打开 RF。
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping
from typing import Any

from domain.configuration.models import (
    MAX_SETTLE_DELAY_S,
    SETTLE_DELAY_KEY,
)
from domain.configuration.validation_common import validate_settle_delay_seconds


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


__all__ = [
    "DEFAULT_AMPLIFIER_SETTLE_DELAY_S",
    "DEFAULT_CABLE_LOSS_SETTLE_DELAY_S",
    "DEFAULT_DRIVER_MAPPING_SETTLE_DELAY_S",
    "MAX_SETTLE_DELAY_S",
    "SETTLE_DELAY_KEY",
    "settle_delay_from_config",
    "settle_delay_seconds",
    "simulation_sleep_fn",
    "require_simulation_time_scale",
]

#: 线损是无源链路、源功率固定 0 dBm，只需要信号源与频谱仪轨迹稳定。
DEFAULT_CABLE_LOSS_SETTLE_DELAY_S = 1.0
#: 驱放与主功放要等功放偏置、热漂移与电源充放电稳定。沿用现有行为 3 s/点；
#: 现场需要更长稳定时间时用 ``other_parameters.settle_delay_s`` 显式覆盖。
DEFAULT_DRIVER_MAPPING_SETTLE_DELAY_S = 3.0
DEFAULT_AMPLIFIER_SETTLE_DELAY_S = 3.0

_MISSING = object()


def settle_delay_from_config(configuration: Any, *, default: float, stage: str) -> float:
    """从正式配置读取本阶段的稳定时间（秒），缺失时返回 ``default``。

    ``configuration`` 既可以是 :class:`TestPlan` 模型（读 ``other_parameters``），
    也接受服务层已经展平成映射形状的配置（同样读 ``other_parameters`` 子对象）。
    """
    value = _raw_settle_delay(configuration)
    return (
        _check(default, stage=stage, source="阶段默认值")
        if value is _MISSING
        else _check(value, stage=stage, source=SETTLE_DELAY_KEY)
    )


def settle_delay_seconds(value: Any, *, default: float, stage: str) -> float:
    """校验一个稳定时间取值；``None`` 表示没有配置，返回 ``default``。

    只接受有限的非负秒数。非法值抛 :class:`ValueError`，让配置问题在服务构造阶段
    暴露，而不是等到现场发现“同一个功率点的读数还在缓慢变化”。
    """
    if value is None:
        return _check(default, stage=stage, source="阶段默认值")
    return _check(value, stage=stage, source=SETTLE_DELAY_KEY)


def _raw_settle_delay(configuration: Any) -> Any:
    """从模型或映射配置里取配置值，区分未设置与显式空值。

    三种形状都要支持：完整配置模型（``test_plan`` 子对象）、直接给出的
    :class:`TestPlan`（它自己就带 ``other_parameters``），以及服务层的映射配置。
    """
    if isinstance(configuration, Mapping):
        plan = _mapping(configuration.get("test_plan", configuration))
        parameters = plan.get("other_parameters")
    else:
        plan = getattr(configuration, "test_plan", configuration)
        parameters = getattr(plan, "other_parameters", None)
    return _mapping(parameters).get(SETTLE_DELAY_KEY, _MISSING)


def _check(value: Any, *, stage: str, source: str) -> float:
    try:
        return validate_settle_delay_seconds(value)
    except ValueError as error:
        raise ValueError(f"{stage} 的稳定时间（{source}）{error}") from error


class _SimulationSleep:
    """保留普通一参数调用，同时向测量服务提供可取消的倍率等待。"""

    def __init__(self, scale: float) -> None:
        self._scale = scale

    def _delay(self, seconds: float) -> float:
        try:
            delay = float(seconds) / self._scale
        except (TypeError, ValueError) as error:
            raise ValueError(
                f"sleep_fn 只接受数字时长，收到 {seconds!r}"
            ) from error
        return delay

    def __call__(self, seconds: float) -> None:
        delay = self._delay(seconds)
        if delay > 0:
            time.sleep(delay)

    def wait_cancellable(self, seconds: float, token) -> None:
        token.wait(self._delay(seconds))


def require_simulation_time_scale(value: Any) -> float:
    """校验仿真快放倍率；布尔值、非有限数和非正数均拒绝。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(
            f"time_scale 必须是数字，收到 {type(value).__name__}"
        )
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"time_scale 必须是有限正数，收到 {value!r}")
    return number


def simulation_sleep_fn(time_scale: float) -> Callable[[float], None]:
    """返回按 ``time_scale`` 缩短休眠时长的 ``sleep_fn``。

    只缩放休眠时长，不改变事件顺序、进度分母或结果计算。调用对象额外实现
    ``wait_cancellable(seconds, token)``，让测量服务用同一令牌中断仿真等待；
    ``time_scale == 1`` 时保留真实时序（手动验收），合法的 ``0 < scale < 1``
    会按比例放慢等待。
    """
    return _SimulationSleep(require_simulation_time_scale(time_scale))
