"""配置模型与运行映射的 JSON 文档序列化 helper。

归属：domain。只依赖标准库，不依赖其它配置模块、基础设施、VISA 或 Qt。
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping


def _list_value(value: Any) -> List[Any]:
    return list(value) if isinstance(value, list) else []


def _mapping_value(value: Any) -> Dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _route_document(value: Any) -> Any:
    """把一条路由收敛成 v1.1 的两段对象。

    正式模型允许调用方直接传入路由值对象（例如 application 的 ``SupplyChannel``），
    而 domain 不能反向依赖 application。``to_dict`` 必须只输出 JSON 原生类型，因此
    这里按 ``supply_id`` / ``channel`` 两个属性投影，不猜其它字段。未知形状原样返回，
    让正式校验报告问题。
    """
    if isinstance(value, Mapping):
        return {"supply_id": value.get("supply_id"), "channel": value.get("channel")}
    # application 的 ``DrainChannel`` 是“可选路由”包装：未配置时写 None，配置后
    # 解包到内层路由。domain 不导入该类型，只按属性形状识别。
    if hasattr(value, "route"):
        inner = value.route
        return None if inner is None else _route_document(inner)
    supply_id = getattr(value, "supply_id", None)
    channel = getattr(value, "channel", None)
    if isinstance(supply_id, str) and isinstance(channel, str):
        return {"supply_id": supply_id, "channel": channel}
    return value


def _drain_document(value: Any) -> Any:
    """把漏极字段收敛成 JSON 原生形状：``None``、单条路由对象或路由对象列表。

    ``drain_channel`` 兼容两种文档形状：旧配置写单条路由，配置页多选漏极时写列表。
    值对象（例如 application 的 ``DrainChannel``）按 ``routes`` 展开；单元素列表仍
    写成单条对象，保持旧文档与黄金样例的原样形状。
    """
    if isinstance(value, (list, tuple)):
        documents = [_route_document(item) for item in value]
        return _single_or_list(documents)
    routes = getattr(value, "routes", None)
    if routes is not None and not isinstance(value, (str, bytes, Mapping)):
        documents = [_route_document(item) for item in routes]
        return _single_or_list(documents)
    return _route_document(value)


def _single_or_list(documents: list[Any]) -> Any:
    if not documents:
        return None
    return documents[0] if len(documents) == 1 else documents


def _plan_document(value: Any) -> Any:
    """把一组上电计划收敛成 v1.1 的 ``{power_sequence, inter_channel_delay_s}``。

    与 :func:`_route_document` 同理：值对象（例如 application 的 ``PowerPlan``）
    不能直接进入 ``to_dict``，否则运行快照无法 JSON 序列化。顺序保持不变。
    """
    if isinstance(value, Mapping):
        sequence = value.get("power_sequence")
        return {
            "power_sequence": (
                [_route_document(item) for item in sequence]
                if isinstance(sequence, (list, tuple))
                else sequence
            ),
            "inter_channel_delay_s": value.get("inter_channel_delay_s"),
        }
    sequence = getattr(value, "power_sequence", None)
    if sequence is not None:
        return {
            "power_sequence": [_route_document(item) for item in sequence],
            "inter_channel_delay_s": getattr(value, "inter_channel_delay_s", None),
        }
    return value
