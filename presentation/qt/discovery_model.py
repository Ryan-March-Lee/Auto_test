"""设备发现的共享内核模型：扫描模式、设备排序、标签、网段解析与卡片辅助。

流程位置：QML 的 ``quick/discovery_session.py`` 展示的发现结果与绘制/排布共享模型本模块给出两端共用的
“结果投影”：扫描方式选项、设备码/型号/角色的界面标签、卡片显示顺序、卡片状态文案与
扫描框初值的网段推导。面板与 Quick 会话都从这里取，不再各自拼一份。

边界：

- 只依赖标准库与 ``application`` 端口、``domain`` 标签/身份：不导入 Qt，也不导入任何一个
  面板或页面宿主，因此 QML 独立路径取它不会把 ``QWidget`` 拖进导入闭包。
- 函数只处理传入的设备对象（鸭子类型读取 ``identity``/``known_role``/``registered``），
  不持有控件状态、不缓存上一次结果。
- 扫描本身不在这里：worker 在 :mod:`presentation.qt.discovery_worker`，流程状态仍在面板
  与后续的发现流程模块里。
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any, Sequence

from application.ports.device_discovery import SCAN_MODE_NETWORK, SCAN_MODE_SIMULATED
from domain.instruments.labels import instrument_display_label, supply_identity_text
from domain.instruments.models import (
    POWER_SUPPLY_ROLE,
    canonical_role,
)

# 角色标签是“本次测试语义”，与设备身份（完整设备码）分开：设备可以换 IP，角色不会变。
# 角色值来自设备表 ``instruments.json`` 的 ``role`` 字段，这里只负责显示。电源的类别是
# ``power_supply``（多台共用，按缩写设备码区分），不再有 ``PS1``..``PS4`` 这类槽位编号。
ROLE_LABELS: dict[str, str] = {
    "signal_generator": "信号发生器",
    "spectrum_analyzer": "频谱分析仪",
    POWER_SUPPLY_ROLE: "电源",
}
# 型号准入提示的唯一表现层映射：S3 DTO 原样携带状态/原因，只有这里转成用户可读文案。
# 未知或尚未选角色的组合返回空串，不猜型号支持状态。
MODEL_SUPPORT_TEXT: dict[tuple[str, str], str] = {
    ("unsupported", "known_rule_rejection"): "当前不支持",
    ("undeclared", "rule_undeclared"): "未声明",
    ("undeclared", "identity_insufficient"): "信息不足",
    ("supported", "none"): "型号规则已支持",
}


def model_support_text(status: Any, reason: Any) -> str:
    """把型号规则的 ``(状态, 原因)`` 投影成对话框与卡片共用的提示文案。"""
    status_value = getattr(status, "value", status)
    reason_value = getattr(reason, "value", reason)
    return MODEL_SUPPORT_TEXT.get((str(status_value or ""), str(reason_value or "")), "")
SCAN_MODE_CHOICES: tuple[tuple[str, str], ...] = (
    (SCAN_MODE_SIMULATED, "模拟设备（离线演示）"),
    (SCAN_MODE_NETWORK, "真实网络扫描"),
)
# 卡片显示顺序（仪表配置页）：信号发生器固定在第一位，频谱仪固定在已登记仪器的最后，
# 未登记与无法识别的设备始终排在全部卡片最后；其余已登记设备（电源等）落在中间。
# 每一组内部保持扫描结果原有的顺序（稳定排序），所以多台电源按 IP 顺序排列。
_CARD_ORDER_SIGNAL = 0
_CARD_ORDER_OTHER_REGISTERED = 1
_CARD_ORDER_SPECTRUM = 2
_CARD_ORDER_NOT_REGISTERED = 3
_IP_PATTERN = re.compile(r"(\d{1,3}(?:\.\d{1,3}){3})")


def role_label(role: Any) -> str:
    """返回角色的界面标签；未登记或未知角色返回空串。"""
    return ROLE_LABELS.get(str(role or ""), "")


def device_heading(device: Any) -> str:
    """结果表里的一行设备描述。

    每类设备都写“身份在前、类别在后”，具体格式由 ``domain.instruments.labels`` 提供，
    界面不各自拼括号：

    - 电源：``DP832A（DP8B1519，电源）``——型号在前，缩写设备码在括号里；
    - 信号源 / 频谱仪：``SMW200A（5462，信号发生器）``——同样型号在前，缩写设备码用来区分
      同型号的另一台；没有缩写码时退回型号；
    - 未登记设备：``未知设备（型号）``。

    卡片与下拉框都遵循“型号（缩写设备码）”；服务端匹配始终只用 ``device_key``。
    """
    role = canonical_role(getattr(device, "known_role", None))
    heading = str(device.display_name)
    role_text = role_label(role)
    identity = getattr(device, "identity", None)
    short_label = str(getattr(device, "label", "") or "").strip()
    model = str(getattr(identity, "model", "") or "").strip()
    if short_label and model:
        return instrument_display_label(short_label, model, role_text)
    if short_label:
        return f"{short_label}（{role_text}）" if role_text else short_label
    return f"{heading}（{role_text}）" if role_text else heading


def device_applicable(device: Any) -> bool:
    """这台设备能否被应用：身份可解析，且设备表登记了固定测试角色。"""
    return bool(device.has_identity and canonical_role(device.known_role))


def device_registrable(device: Any, *, simulated: bool) -> bool:
    """这台设备是否具备显式登记入口的资格。

    只看身份可解析、尚未登记与当前扫描结果是否真实；不从 ``status``/``selectable``
    或角色文案推断。用户显式选角色是提交条件，不在这里预判。
    """
    return bool(
        device.has_identity
        and not getattr(device, "registered", False)
        and not simulated
    )


def card_display_order_key(device: Any) -> int:
    """卡片显示顺序的分组键：信号源第一，频谱仪在已登记仪器最后，未登记设备最后。

    只有“已登记且登记了角色”的仪器才参与前三组的判定；未登记、无法识别以及已登记
    但角色缺失的设备都不会被排到信号源或频谱仪的位置。频谱仪必须排在**所有**已登记
    仪器之后，因此“已登记但既不是信号源也不是频谱仪”的设备（电源、没有角色的旧条目）
    都归到中间一组。
    """
    if not getattr(device, "registered", False):
        return _CARD_ORDER_NOT_REGISTERED
    role = canonical_role(getattr(device, "known_role", None))
    if role == "signal_generator":
        return _CARD_ORDER_SIGNAL
    if role == "spectrum_analyzer":
        return _CARD_ORDER_SPECTRUM
    return _CARD_ORDER_OTHER_REGISTERED


def order_devices_for_cards(devices: Sequence[Any]) -> list[Any]:
    """按仪表配置页的卡片顺序排列设备；同一组内保持传入顺序（稳定排序）。"""
    return sorted(devices, key=card_display_order_key)


def card_heading(device: Any, visitor_index: int = 0) -> str:
    """卡片上的设备名：统一用“型号（缩写设备码）”；读不出身份时用兜底显示名。

    电源与信号源/频谱仪采用同一种写法：型号在前，括号里的缩写设备码区分同型号的另一台
    （电源的缩写码同时是 ``supply_id``）。没有缩写码时（旧设备表还没保存过）只显示型号；
    “未知设备 (型号)”这类兜底文本原样显示。身份完全读不出来的地址改称 ``未识别设备 #n``
    （``visitor_index`` 由面板分配）：它有卡片、有访客编号，但没有可写的身份。
    """
    if getattr(device, "is_unidentified", False):
        return f"未识别设备 #{max(1, int(visitor_index or 0))}"
    if not getattr(device, "registered", False):
        return str(getattr(device, "display_name", "") or "").strip() or "未命名设备"
    label = str(getattr(device, "label", "") or "").strip()
    model = card_model(device)
    identity = getattr(device, "identity", None)
    full_code = str(getattr(identity, "full_code", "") or "").strip()
    if label and model:
        return instrument_display_label(label, model)
    if model and full_code:
        # 还没有缩写设备码（旧设备表未保存过）：卡片标题用型号 + 完整设备码，
        # 既不凭空造一个短码，也让同型号的两台设备各自有唯一标题。
        return f"{model}（{full_code}）"
    if label:
        return label
    return str(getattr(device, "display_name", "") or "").strip() or "未命名设备"


def card_model(device: Any) -> str:
    """卡片上的型号；读不出身份时为空串（角色徽标单独显示状态）。"""
    identity = getattr(device, "identity", None)
    return str(getattr(identity, "model", "") or "").strip() if identity is not None else ""


def card_status_text(device: Any) -> str:
    """不能选中的卡片上的状态说明；可应用的设备返回空串。"""
    if device.is_unidentified:
        return "无法识别"
    if not device.is_known:
        return "未登记 · 不能应用"
    if not device.has_role:
        return "未分配角色 · 不能应用"
    return ""


def subnet_from_address(address: Any) -> str | None:
    """从已有 VISA 地址推导 ``/24`` 网段，作为扫描框的初值。"""
    if not isinstance(address, str):
        return None
    match = _IP_PATTERN.search(address)
    if match is None:
        return None
    try:
        return str(ipaddress.IPv4Network(f"{match.group(1)}/24", strict=False))
    except ValueError:
        return None


def card_tooltip(device: Any, code_detail: str = "") -> str:
    """卡片的悬浮提示：身份详情、角色变化与无法应用的原因都写在这里。"""
    identity = device.identity
    lines: list[str] = [device_heading(device)]
    if identity is not None and device.is_power_supply:
        lines.append(
            supply_identity_text(
                device.label, identity.model, identity.full_code, identity.device_key
            )
        )
        if device.idn:
            lines.append(str(device.idn))
    elif identity is not None:
        lines.append(f"{identity.model} / {identity.vendor}")
        if device.label:
            lines.append(f"短标签 {device.label}")
        if device.idn:
            lines.append(str(device.idn))
    elif device.error:
        lines.append(device.error)
    if code_detail:
        lines.append(code_detail)
    status = card_status_text(device)
    if device.is_unidentified:
        lines.append("端口有应答但 *IDN? 无法解析，不能应用")
    elif device.is_unknown_identity:
        lines.append("未在设备表 instruments.json 中登记，无法确定测试角色；请先登记设备")
    elif not device.has_role:
        lines.append("设备表没有登记这台设备的测试角色（role）；补上后才能应用")
    elif device.is_power_supply and not device.label:
        lines.append(
            "设备表里还没有这台电源的缩写设备码（label），当前显示的是型号，"
            "也无法写入配置引用；保存一次设备表后会自动补上"
        )
    elif status:
        lines.append(status)
    return "\n".join(line for line in lines if line)


__all__ = [
    "MODEL_SUPPORT_TEXT",
    "ROLE_LABELS",
    "SCAN_MODE_CHOICES",
    "card_display_order_key",
    "card_heading",
    "card_model",
    "card_status_text",
    "card_tooltip",
    "device_applicable",
    "device_heading",
    "device_registrable",
    "model_support_text",
    "order_devices_for_cards",
    "role_label",
    "subnet_from_address",
]
