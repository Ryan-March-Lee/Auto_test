"""运行流程状态枚举；只描述协调器与外围模块共享的呈现层流程状态。"""

from enum import Enum


class RunFlowState(str, Enum):
    """运行流程状态；只由协调器写入，页面只渲染状态文案。

    ``FINALIZING`` 覆盖“待提交运行已冻结、正在做只读连接检查”的完整窗口。连接
    失败时不会退化成“运行已提交但没有端口”：协调器要么把 ``_pending_run`` 与
    新端口一起提交为 ``CONNECTED``，要么补偿 ``_pending_run`` 并回到
    ``RECONNECT_REQUIRED``/``CONFIGURING``；补偿或清理失败则停在
    ``MANUAL_CLEANUP_REQUIRED``，阻止新的最终动作与测量。

    旧 UI 回放的独立模拟状态已删除：仿真运行与正式运行共用 ``CONNECTED``，
    由协调器持有的仿真上下文决定端口读数来源。
    """

    DEVICE_SELECTION = "device_selection"
    CONFIGURING = "configuring"
    FINALIZING = "finalizing"
    CONNECTED = "connected"
    RECONNECT_REQUIRED = "reconnect_required"
    MANUAL_CLEANUP_REQUIRED = "manual_cleanup_required"
