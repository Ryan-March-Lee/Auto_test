"""型号准入的领域纯规则：三态状态与四个非本地化原因码。

本模块是型号支持判定的唯一来源：

- 状态固定为 ``supported``、``unsupported``、``undeclared``；
- 原因码固定为 ``none``、``known_rule_rejection``、``rule_undeclared``、
  ``identity_insufficient``；
- ``supported`` 只配 ``none``，``unsupported`` 只配
  ``known_rule_rejection``，``undeclared`` 配 ``rule_undeclared`` 或
  ``identity_insufficient``。原因码不是界面文案或异常文本。

频谱仪按原始 ``*IDN?`` 文本的前两段（厂商、型号）判定：逐段 strip 后
casefold，不折叠字段内部空白，保留 Ceyear 两个厂商别名与 4082F。两段齐全
且均有效时，即使响应只有两段（登记解析要求三段）也属于型号规则可判定的
输入；前两段缺有效字段归为身份信息不足，只有两段齐全但不在准入集合内才
归为明确拒绝。

电源按结构化身份中的厂商、型号及订单号条件判定 RIGOL DP832A/DP821A 且
``order_no is None``；缺厂商或型号字段时归为身份信息不足，其余不满足准入
条件的情况归为明确拒绝。信号源没有型号准入规则：结构化身份充分时报告
“未声明”，缺身份字段时报告“信息不足”，两者都不归为明确拒绝。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Final

from .models import DEVICE_ROLES, POWER_SUPPLY_ROLE, InstrumentIdentity


SUPPORTED_POWER_MODELS: Final = ("DP832A", "DP821A")
RIGOL_VENDOR_NAMES: Final = frozenset({"rigol technologies", "rigol"})
CEYEAR_VENDOR_NAMES: Final = frozenset({"ceyear", "ceyear technologies"})
CEYEAR_SPECTRUM_MODEL: Final = "4082F"

_SPECTRUM_ANALYZER_ROLE: Final = "spectrum_analyzer"
_SIGNAL_GENERATOR_ROLE: Final = "signal_generator"


class ModelSupportStatus(str, Enum):
    """型号准入的三态状态。"""

    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    UNDECLARED = "undeclared"

    def __str__(self) -> str:
        return self.value


class ModelSupportReason(str, Enum):
    """型号判定的非本地化原因码。"""

    NONE = "none"
    KNOWN_RULE_REJECTION = "known_rule_rejection"
    RULE_UNDECLARED = "rule_undeclared"
    IDENTITY_INSUFFICIENT = "identity_insufficient"

    def __str__(self) -> str:
        return self.value


_ALLOWED_REASONS: Final = {
    ModelSupportStatus.SUPPORTED: frozenset({ModelSupportReason.NONE}),
    ModelSupportStatus.UNSUPPORTED: frozenset({ModelSupportReason.KNOWN_RULE_REJECTION}),
    ModelSupportStatus.UNDECLARED: frozenset({
        ModelSupportReason.RULE_UNDECLARED,
        ModelSupportReason.IDENTITY_INSUFFICIENT,
    }),
}


@dataclass(frozen=True)
class ModelSupport:
    """一次型号判定的状态与原因投影。"""

    status: ModelSupportStatus
    reason: ModelSupportReason

    def __post_init__(self) -> None:
        status = ModelSupportStatus(self.status)
        reason = ModelSupportReason(self.reason)
        if reason not in _ALLOWED_REASONS[status]:
            raise ValueError(
                f"型号支持状态 {status.value!r} 不允许原因码 {reason.value!r}"
            )
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "reason", reason)

    @property
    def is_supported(self) -> bool:
        return self.status is ModelSupportStatus.SUPPORTED


def _supported() -> ModelSupport:
    return ModelSupport(ModelSupportStatus.SUPPORTED, ModelSupportReason.NONE)


def _known_rejection() -> ModelSupport:
    return ModelSupport(
        ModelSupportStatus.UNSUPPORTED, ModelSupportReason.KNOWN_RULE_REJECTION
    )


def _rule_undeclared() -> ModelSupport:
    return ModelSupport(
        ModelSupportStatus.UNDECLARED, ModelSupportReason.RULE_UNDECLARED
    )


def _identity_insufficient() -> ModelSupport:
    return ModelSupport(
        ModelSupportStatus.UNDECLARED, ModelSupportReason.IDENTITY_INSUFFICIENT
    )


def _structured_identity_has_model_fields(
    identity: InstrumentIdentity | None,
) -> bool:
    return (
        identity is not None
        and isinstance(identity.vendor, str)
        and isinstance(identity.model, str)
        and bool(identity.vendor.strip())
        and bool(identity.model.strip())
    )


def power_supply_model_support(
    identity: InstrumentIdentity | None,
) -> ModelSupport:
    """判定结构化电源身份：RIGOL DP832A/DP821A 且无订单号才通过。"""
    if identity is None or not _structured_identity_has_model_fields(identity):
        return _identity_insufficient()
    if (
        identity.vendor.casefold() in RIGOL_VENDOR_NAMES
        and identity.model in SUPPORTED_POWER_MODELS
        and identity.order_no is None
    ):
        return _supported()
    return _known_rejection()


def spectrum_analyzer_model_support(raw_idn: str | None) -> ModelSupport:
    """判定原始频谱仪 *IDN? 前两段：Ceyear 两别名与 4082F。"""
    if not isinstance(raw_idn, str):
        return _identity_insufficient()
    fields = [field.strip().casefold() for field in raw_idn.split(",")]
    if len(fields) < 2 or not fields[0] or not fields[1]:
        return _identity_insufficient()
    if (
        fields[0] in CEYEAR_VENDOR_NAMES
        and fields[1] == CEYEAR_SPECTRUM_MODEL.casefold()
    ):
        return _supported()
    return _known_rejection()


def signal_generator_model_support(
    identity: InstrumentIdentity | None,
) -> ModelSupport:
    """信号源没有型号准入规则：充分身份为未声明，缺身份为信息不足。"""
    if _structured_identity_has_model_fields(identity):
        return _rule_undeclared()
    return _identity_insufficient()


def project_model_support(
    role: str,
    *,
    identity: InstrumentIdentity | None = None,
    raw_idn: str | None = None,
) -> ModelSupport:
    """供应用层只读预览与登记投影的统一纯规则入口。

    角色决定输入语义：频谱仪只读原始 ``raw_idn``，电源与信号源只读结构化
    ``identity``。角色不属于 ``DEVICE_ROLES`` 时显式失败，不猜默认值。
    """
    if role not in DEVICE_ROLES:
        raise ValueError(f"未知设备角色: {role!r}")
    if role == POWER_SUPPLY_ROLE:
        return power_supply_model_support(identity)
    if role == _SPECTRUM_ANALYZER_ROLE:
        return spectrum_analyzer_model_support(raw_idn)
    if role == _SIGNAL_GENERATOR_ROLE:
        return signal_generator_model_support(identity)
    raise ValueError(f"未知设备角色: {role!r}")


__all__ = [
    "CEYEAR_SPECTRUM_MODEL",
    "CEYEAR_VENDOR_NAMES",
    "ModelSupport",
    "ModelSupportReason",
    "ModelSupportStatus",
    "RIGOL_VENDOR_NAMES",
    "SUPPORTED_POWER_MODELS",
    "power_supply_model_support",
    "project_model_support",
    "signal_generator_model_support",
    "spectrum_analyzer_model_support",
]
