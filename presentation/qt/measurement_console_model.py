"""测量控制台检查模型：运行时间文案与前置检查的纯实现。

本模块只描述控制台要显示的运行事实与前置检查，不创建控件，也不依赖
QWidget、QuickHost 或页面装配。Widgets 的 ``MeasurementRunConsole`` 与
独立 QML 会话共用这些函数，因此检查状态、文案和时间格式只有一份实现。

- ``CheckState`` / ``ConsoleCheck``：三种显示状态与一行检查；
- ``run_started_text``：把生成型运行标识折成本地开始时间；
- ``run_session_check`` / ``input_check`` / ``wiring_check`` / ``archive_check``：
  页面现有判据的只读检查结论。

颜色与字号由控件侧的主题选择器负责；本模块不读取主题，也不弹窗。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

__all__ = [
    "CheckState",
    "ConsoleCheck",
    "archive_check",
    "input_check",
    "run_session_check",
    "run_started_text",
    "wiring_check",
]


class CheckState(str, Enum):
    """前置检查的三种显示状态；不包含“失败”，失败由状态面板与日志承担。"""

    READY = "ready"
    WAITING = "waiting"
    OPTIONAL = "optional"


@dataclass(frozen=True)
class ConsoleCheck:
    """一行前置检查：标签、LED 状态与右侧的短说明。"""

    label: str
    state: CheckState
    detail: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError("检查标签不能为空")
        if not isinstance(self.state, CheckState):
            raise TypeError("检查状态必须是 CheckState")
        if not isinstance(self.detail, str):
            raise TypeError("检查说明必须是字符串")


_RUN_ID_TIMESTAMP_FORMAT = "%Y%m%dT%H%M%SZ"


def run_started_text(run_id: str | None) -> str | None:
    """把生成的运行标识折成本地开始时间；不是生成型标识时返回 ``None``。

    ``run_id`` 的契约是 ``<UTC 时间戳>_<随机串>``（见
    :func:`domain.run.models.generate_run_id`）。日常界面只需要“哪一次、什么时候”，
    因此这里只取前 16 位解析时间并转成本地时区；随机串不参与展示。历史目录名或测试
    替身里的非生成型标识无法可靠解析，返回 ``None``，由调用方显示“已连接运行”，
    完整值仍留在 tooltip。
    """
    if not isinstance(run_id, str):
        return None
    cleaned = run_id.strip()
    if len(cleaned) < 16:
        return None
    try:
        moment = datetime.strptime(cleaned[:16], _RUN_ID_TIMESTAMP_FORMAT)
    except ValueError:
        return None
    return (
        moment.replace(tzinfo=timezone.utc)
        .astimezone()
        .strftime("%Y-%m-%d %H:%M")
    )


def run_session_check(run_id: str | None) -> ConsoleCheck:
    """执行会话是否已经具备当前运行；只读无副作用的运行标识。

    不能用 ``resolve_measurement_run()``：它在未连接时会弹出错误对话框，而控制台
    会在每次切页/状态变化时刷新。运行标识只由 ``current_run_id()`` 这类纯查询给出。
    """
    if isinstance(run_id, str) and run_id.strip():
        return ConsoleCheck("执行会话", CheckState.READY, "已连接运行")
    return ConsoleCheck("执行会话", CheckState.WAITING, "请先连接仪器")


def input_check(label: str, selected: bool) -> ConsoleCheck:
    """校准输入是否已经由用户显式选择；只读页面保存的选择状态。"""
    if not isinstance(selected, bool):
        raise TypeError("校准输入选择状态必须是 bool")
    if selected:
        return ConsoleCheck(label, CheckState.READY, "已选择")
    return ConsoleCheck(label, CheckState.WAITING, "待选择")


def wiring_check() -> ConsoleCheck:
    """接线没有常驻确认状态：只在开始弹窗里确认，控制台如实说明。"""
    return ConsoleCheck("接线确认", CheckState.OPTIONAL, "开始时确认")


def archive_check(directory: str | None, *, configured: bool) -> ConsoleCheck:
    """归档位置是否可用；没有运行或没有 provider 时给出不同说明。"""
    if not isinstance(configured, bool):
        raise TypeError("归档配置状态必须是 bool")
    if not configured:
        return ConsoleCheck("结果归档", CheckState.WAITING, "未配置归档位置")
    if directory:
        return ConsoleCheck("结果归档", CheckState.READY, "已就绪")
    return ConsoleCheck("结果归档", CheckState.WAITING, "等待运行")
