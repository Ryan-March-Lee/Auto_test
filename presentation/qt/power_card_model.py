"""电源通道卡片的纯数据模型、卡片数据读取辅助与常量（不依赖 Qt）。

本模块只保留共享的卡片数据、通道角色、工作值范围与尺寸常量；旧 Widgets 卡片控件
已在 PG-05 H9b 退役，这里不再承担任何控件再导出。卡面输入框的显示上下界只约束控件
能填到哪里，正式校验的合法范围仍在 domain。

本模块登记在 ``tests/test_presentation_boundaries.py`` 的 Qt-free 表现层模块表里，
因此只允许纯 Python：不导入 ``PySide6``，也不导入任何控件/页面模块。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any, Mapping

from application.dto.amplifier_inputs import (
    DEFAULT_POWER_ON_DELAY_S,
    MAX_INTER_CHANNEL_DELAY_S,
)

__all__ = [
    "CHANNEL_MODE_LABELS",
    "CHANNEL_MODES",
    "CHANNEL_NAMES",
    "POWER_CARD_COLUMNS",
    "POWER_CARD_GAP",
    "POWER_CARD_HEIGHT",
    "POWER_CARD_MORPH_MS",
    "POWER_CARD_RADIUS",
    "POWER_CARD_WIDTH",
    "POWER_INTRO_FADE_MS",
    "POWER_WALL_SHADOW_PAD",
    "POWER_WALL_SIDE_MARGIN",
    "PROTECTION_KINDS",
    "PowerChannelData",
    "PowerSupplyCardData",
    "VALUE_DECIMALS",
    "VALUE_KINDS",
    "VALUE_LIMITS",
    "power_card_data",
]

#: 卡面数值框的显示上下界：只约束输入框能填到哪里，正式校验的合法范围在 domain。
VALUE_LIMITS = {
    "voltage": (0.0, 50.0),
    "current": (0.0, 10.0),
}
#: 数值框保留的小数位，与配置里保护阈值的显示精度一致。
VALUE_DECIMALS = 2

#: 电源固定两个通道，顺序也是卡面上的左右顺序：左边 CH1，右边 CH2。
CHANNEL_NAMES = ("CH1", "CH2")

#: 通道供电角色，顺序既是滚筒从上到下的档位顺序，也是点击切换顺序：
#: 点一下切到下一档，第三下回到 OFF，滚筒随之向上滚一档。
CHANNEL_MODES = ("off", "dut", "driver")
CHANNEL_MODE_LABELS = {
    "off": "OFF",
    "driver": "Driver",
    "dut": "DUT",
}

#: 卡片逻辑尺寸：440×186，在通道行下多留一行“上电顺序 / 间隔”。
POWER_CARD_WIDTH = 440
POWER_CARD_HEIGHT = 186

#: 卡片圆角：比通用卡片（``theme.CARD_RADIUS`` = 8）更大，440 宽的卡面才看得出轮廓。
POWER_CARD_RADIUS = 12.0

#: 卡片墙与展开动画共用的版面常量（QML 视图按同一组数值排布与缩放）。
POWER_CARD_GAP = 22.0
POWER_CARD_COLUMNS = 3
POWER_WALL_SIDE_MARGIN = 16.0
POWER_WALL_SHADOW_PAD = 8.0
#: 排布 → 电源配置的卡片展开与标题/导航淡入时长（毫秒）。
POWER_CARD_MORPH_MS = 520
POWER_INTRO_FADE_MS = 180

#: 两个工作值的字段名，顺序与卡面 ``VS`` / ``IS`` 的左右顺序一致。
VALUE_KINDS = ("voltage", "current")
#: 第二行是保护勾选框，顺序也是卡面上的左右顺序：左电压、右电流。
PROTECTION_KINDS = ("voltage", "current")


# ---- 数据 ------------------------------------------------------------------


def _finite_non_negative(value: Any, name: str) -> float:
    """通道数值的显示口径：非 bool 的有限非负数；其余输入直接报错。

    卡片是只读资产，不替调用方把非法值静默换成 0：错误值应该停在构造阶段，
    而不是在卡面上显示成看起来正常的 ``0.00``。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} 必须是数字，收到 {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} 必须是有限数字，收到 {value!r}")
    if number < 0.0:
        raise ValueError(f"{name} 不能为负数，收到 {value!r}")
    return number


def _power_delay(value: Any) -> float:
    """上电间隔：有限、非负且不超过计划间隔的统一上限。"""
    number = _finite_non_negative(value, "上电间隔")
    if number > MAX_INTER_CHANNEL_DELAY_S:
        raise ValueError(
            f"上电间隔不能超过 {MAX_INTER_CHANNEL_DELAY_S:g}s，收到 {number}s"
        )
    return number


@dataclass(frozen=True)
class PowerChannelData:
    """一个电源通道在卡面上的快照：供电角色 + 两个工作值 + 两个保护开关。

    ``channel`` 只能是 ``CH1`` / ``CH2``；``mode`` 是 ``off`` / ``driver`` /
    ``dut``，分别表示通道关闭、给驱放供电、给功放供电。``enabled`` 保留为派生
    字段（``mode != "off"``），旧调用方仍可读；构造时如果 ``enabled=False``，
    ``mode`` 会被规整成 ``off``，两者不会出现矛盾状态。两个数值依次是电压设定、
    电流设定，单位分别是 V、A。保护阈值不再出现在卡面上，只保留“是否启用电压/
    电流保护”两个状态，阈值仍由配置读取按工作值的 110% 推导。``efficiency_calibration_enabled``
    是卡面 ``Cal.`` 开关的效率计算标记，与通道开关无关，两个通道可以同时为真。
    数据类只做“有限且非负”的显示校验，0–50 V / 0–10 A 的输入上下界由卡面输入
    控件约束，不在数据快照里夹值。
    """

    channel: str
    enabled: bool = True
    voltage_set: float = 0.0
    current_set: float = 0.0
    voltage_protection_enabled: bool = False
    current_protection_enabled: bool = False
    #: 是否标记为效率计算通道；两个通道可以同时为真。
    efficiency_calibration_enabled: bool = False
    mode: str = "driver"
    #: 本通道在其上电计划里的 1-based 位置；不在计划里时为 ``None``。
    power_order: int | None = None
    #: 所在计划的路由总数；决定顺序下拉框的选项数量，``0`` 表示不参与上电。
    power_order_count: int = 0
    #: 本通道上电后等待多少秒再发下一条上电命令；缺省 2s。
    power_delay_s: float = DEFAULT_POWER_ON_DELAY_S

    def __post_init__(self) -> None:
        if self.channel not in CHANNEL_NAMES:
            raise ValueError(
                f"通道必须是 {' / '.join(CHANNEL_NAMES)}，收到 {self.channel!r}"
            )
        if self.mode not in CHANNEL_MODES:
            raise ValueError(
                f"通道角色必须是 {' / '.join(CHANNEL_MODES)}，收到 {self.mode!r}"
            )
        for field, label in (
            ("enabled", "enabled"),
            ("voltage_protection_enabled", "电压保护"),
            ("current_protection_enabled", "电流保护"),
            ("efficiency_calibration_enabled", "效率计算标记"),
        ):
            if not isinstance(getattr(self, field), bool):
                raise TypeError(f"通道 {self.channel} 的 {label} 必须是 bool")
        for field, label in (
            ("voltage_set", "电压设定"),
            ("current_set", "电流设定"),
        ):
            object.__setattr__(
                self,
                field,
                _finite_non_negative(getattr(self, field), f"{self.channel} {label}"),
            )
        # ``enabled`` 与 ``mode`` 只保留一份真值：关闭就是 off，开启时保留角色。
        mode = "off" if not self.enabled else self.mode
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "enabled", mode != "off")
        if (
            isinstance(self.power_order_count, bool)
            or not isinstance(self.power_order_count, int)
            or self.power_order_count < 0
        ):
            raise ValueError(
                f"通道 {self.channel} 的上电顺序总数必须是非负整数，"
                f"收到 {self.power_order_count!r}"
            )
        if self.power_order is not None:
            if (
                isinstance(self.power_order, bool)
                or not isinstance(self.power_order, int)
                or self.power_order < 1
            ):
                raise ValueError(
                    f"通道 {self.channel} 的上电顺序必须是正整数或 None，"
                    f"收到 {self.power_order!r}"
                )
            if self.power_order > self.power_order_count:
                raise ValueError(
                    f"通道 {self.channel} 的上电顺序 {self.power_order} "
                    f"超出计划路由数 {self.power_order_count}"
                )
        object.__setattr__(
            self, "power_delay_s", _power_delay(self.power_delay_s)
        )

    def protection_enabled(self, kind: str) -> bool:
        """某种保护的启用状态；``kind`` 只能是 ``voltage`` / ``current``。"""
        if kind == "voltage":
            return self.voltage_protection_enabled
        if kind == "current":
            return self.current_protection_enabled
        raise KeyError(f"保护类型必须是 voltage / current，收到 {kind!r}")

    def with_mode(self, mode: str) -> "PowerChannelData":
        """返回一份只改供电角色的新快照；``off`` 同时把 ``enabled`` 置为假。"""
        if mode not in CHANNEL_MODES:
            raise ValueError(
                f"通道角色必须是 {' / '.join(CHANNEL_MODES)}，收到 {mode!r}"
            )
        return replace(self, mode=mode, enabled=mode != "off")

    def with_protection(self, kind: str, enabled: bool) -> "PowerChannelData":
        """返回一份只改某种保护开关的新快照。"""
        if not isinstance(enabled, bool):
            raise TypeError("enabled 必须是 bool")
        self.protection_enabled(kind)
        return replace(self, **{f"{kind}_protection_enabled": enabled})

    def with_value(self, kind: str, value: Any) -> "PowerChannelData":
        """返回一份只改电压/电流设定值的新快照；非法值在这里就报错。"""
        if kind not in VALUE_KINDS:
            raise KeyError(f"工作值类型必须是 voltage / current，收到 {kind!r}")
        number = _finite_non_negative(value, f"{self.channel} {kind}")
        field = "voltage_set" if kind == "voltage" else "current_set"
        return replace(self, **{field: number})

    def with_efficiency_calibration(self, enabled: bool) -> "PowerChannelData":
        """返回一份只改效率计算标记的新快照；不改供电角色与通道开关。"""
        if not isinstance(enabled, bool):
            raise TypeError("enabled 必须是 bool")
        return replace(self, efficiency_calibration_enabled=enabled)

    def with_power_role(
        self, order: int | None, count: int, delay: Any
    ) -> "PowerChannelData":
        """同时更新上电顺序、可选顺序数与上电间隔。"""
        return replace(
            self,
            power_order=order,
            power_order_count=count,
            power_delay_s=delay,
        )

    def with_power_order(self, order: int | None) -> "PowerChannelData":
        """只改上电顺序，保留计划路由数与间隔。"""
        return replace(self, power_order=order)

    def with_power_delay(self, delay: Any) -> "PowerChannelData":
        """只改上电间隔，保留顺序与计划路由数。"""
        return replace(self, power_delay_s=delay)


@dataclass(frozen=True)
class PowerSupplyCardData:
    """一张电源通道卡片的全部内容：设备码缩写 + 两个通道 + 身份详情。

    ``channels`` 可以按任意顺序传入，构造时会规整成 ``CH1``、``CH2`` 的左右
    顺序，因此调用方不必关心卡面从哪里开始画。两个通道缺一个、重复或名称不合法
    都会在这里报错，而不是画出一张缺一半的卡。

    ``model`` / ``full_code`` / ``device_key`` 只用于悬浮提示里的身份详情（卡面放不下），
    缺哪个就少显示哪一段；它们不参与路由或读写。
    """

    code: str
    channels: tuple[PowerChannelData, ...]
    model: str | None = None
    full_code: str | None = None
    device_key: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.code, str):
            raise TypeError(f"设备码缩写必须是字符串，收到 {self.code!r}")
        object.__setattr__(self, "code", self.code.strip())
        for field in ("model", "full_code", "device_key"):
            value = getattr(self, field)
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{field} 必须是字符串或 None，收到 {value!r}")
            if isinstance(value, str):
                object.__setattr__(self, field, value.strip() or None)
        channels = tuple(self.channels)
        if len(channels) != len(CHANNEL_NAMES):
            raise ValueError(
                f"电源卡片必须正好有 {len(CHANNEL_NAMES)} 个通道，收到 {len(channels)} 个"
            )
        for item in channels:
            if not isinstance(item, PowerChannelData):
                raise TypeError(f"通道数据必须是 PowerChannelData，收到 {item!r}")
        by_name = {item.channel: item for item in channels}
        if set(by_name) != set(CHANNEL_NAMES):
            raise ValueError(
                f"通道必须正好是 {' / '.join(CHANNEL_NAMES)}，收到 "
                f"{sorted(by_name)}"
            )
        object.__setattr__(
            self,
            "channels",
            tuple(by_name[name] for name in CHANNEL_NAMES),
        )

    def channel(self, name: str) -> PowerChannelData:
        """按通道名取快照；名称不合法时抛 ``KeyError``。"""
        for item in self.channels:
            if item.channel == name:
                return item
        raise KeyError(f"卡片里没有通道 {name!r}")

    def with_channel_mode(self, name: str, mode: str) -> "PowerSupplyCardData":
        """返回一份只改某个通道供电角色的新快照（其余值原样保留）。"""
        if mode not in CHANNEL_MODES:
            raise ValueError(
                f"通道角色必须是 {' / '.join(CHANNEL_MODES)}，收到 {mode!r}"
            )
        self.channel(name)
        return replace(
            self,
            channels=tuple(
                item.with_mode(mode) if item.channel == name else item
                for item in self.channels
            ),
        )

    def with_channel_power(
        self,
        name: str,
        order: int | None,
        count: int,
        delay: Any,
    ) -> "PowerSupplyCardData":
        """返回一份只改某个通道上电顺序/可选顺序数/间隔的新快照。"""
        self.channel(name)
        return replace(
            self,
            channels=tuple(
                item.with_power_role(order, count, delay)
                if item.channel == name
                else item
                for item in self.channels
            ),
        )

    def channel_protection(self, name: str, kind: str) -> bool:
        """某个通道某种保护的启用状态；名称/类型不合法时抛 ``KeyError``。"""
        return self.channel(name).protection_enabled(kind)

    def with_channel_protection(
        self, name: str, kind: str, enabled: bool
    ) -> "PowerSupplyCardData":
        """返回一份只改某个通道某种保护开关的新快照（其余值原样保留）。"""
        if not isinstance(enabled, bool):
            raise TypeError("enabled 必须是 bool")
        self.channel(name)
        return replace(
            self,
            channels=tuple(
                item.with_protection(kind, enabled) if item.channel == name else item
                for item in self.channels
            ),
        )

    def with_channel_value(
        self, name: str, kind: str, value: Any
    ) -> "PowerSupplyCardData":
        """返回一份只改某个通道某种工作值的新快照（其余值原样保留）。"""
        self.channel(name)
        return replace(
            self,
            channels=tuple(
                item.with_value(kind, value) if item.channel == name else item
                for item in self.channels
            ),
        )

    def channel_efficiency_calibration(self, name: str) -> bool:
        """某个通道是否被标记为效率计算通道。"""
        return self.channel(name).efficiency_calibration_enabled

    def with_channel_efficiency_calibration(
        self, name: str, enabled: bool
    ) -> "PowerSupplyCardData":
        """返回一份只改某个通道效率计算标记的新快照。"""
        if not isinstance(enabled, bool):
            raise TypeError("enabled 必须是 bool")
        self.channel(name)
        return replace(
            self,
            channels=tuple(
                item.with_efficiency_calibration(enabled)
                if item.channel == name
                else item
                for item in self.channels
            ),
        )


def _number(value: Any, default: float = 0.0) -> float:
    """卡片显示的数值：只接受非 bool 的有限非负数，其余显示为缺省值。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    number = float(value)
    if not math.isfinite(number) or number < 0.0:
        return default
    return number


def _channel_data(name: str, entry: Mapping[str, Any]) -> PowerChannelData:
    channels = entry.get("channels")
    channels = channels if isinstance(channels, Mapping) else {}
    channel = channels.get(name)
    channel = channel if isinstance(channel, Mapping) else {}
    voltage = channel.get("voltage")
    voltage = voltage if isinstance(voltage, Mapping) else {}
    current = channel.get("current")
    current = current if isinstance(current, Mapping) else {}
    raw_delay = channel.get("power_on_delay_s")
    delay = (
        DEFAULT_POWER_ON_DELAY_S
        if raw_delay is None
        else _number(raw_delay, DEFAULT_POWER_ON_DELAY_S)
    )
    return PowerChannelData(
        channel=name,
        # 两个通道始终保留；角色由页面按上电计划回填，缺省是 OFF。
        mode="off",
        voltage_set=_number(voltage.get("value")),
        current_set=_number(current.get("value")),
        # 卡面只保留“是否启用保护”；阈值仍由配置读取按 110% 推导，不在这里显示。
        voltage_protection_enabled=voltage.get("protection_enabled") is True,
        current_protection_enabled=current.get("protection_enabled") is True,
        power_delay_s=delay,
    )


def power_card_data(
    entry: Mapping[str, Any], supply_id: str
) -> PowerSupplyCardData:
    """把一条电源配置读成通道卡片数据；缺字段按 0 与未勾选保护显示。

    两个通道都会出现在卡面上（配置里没有的通道显示 0），通道是否可编辑由计划
    状态统一决定，不从配置里的键是否存在推导。
    """
    label = entry.get("label")
    code = label.strip() if isinstance(label, str) and label.strip() else supply_id
    model = entry.get("model")
    full_code = entry.get("full_code")
    device_key = entry.get("device_key")
    return PowerSupplyCardData(
        code=code,
        model=model if isinstance(model, str) else None,
        full_code=full_code if isinstance(full_code, str) else None,
        device_key=device_key if isinstance(device_key, str) else None,
        channels=tuple(_channel_data(name, entry) for name in CHANNEL_NAMES),
    )
