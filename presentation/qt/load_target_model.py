"""测量页“加载数据”入口的纯数据模型。

本模块只描述页面**已经保存的事实**如何变成界面文案：可加载的来源（键、按钮文案、
当前已选来源）与来源/tooltip 文本。它不打开对话框、不打开文件选择器、不读文件，
也不碰应用层；Qt Quick 页面只消费这里的纯数据结果。

Quick 会话与管理页共用这里的说法，避免各写一套格式。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping

#: 「加载数据」入口的三大互斥分类（校准输入、完整结果、未完成测量）。
LOAD_CATEGORY_CALIBRATION = "calibration"
LOAD_CATEGORY_FORMAL_RESULT = "formal_result"
LOAD_CATEGORY_UNFINISHED = "unfinished"
LOAD_CATEGORIES = (
    LOAD_CATEGORY_CALIBRATION,
    LOAD_CATEGORY_FORMAL_RESULT,
    LOAD_CATEGORY_UNFINISHED,
)
LOAD_CATEGORY_LABELS: Mapping[str, str] = MappingProxyType(
    {
        LOAD_CATEGORY_CALIBRATION: "校准输入",
        LOAD_CATEGORY_FORMAL_RESULT: "完整结果",
        LOAD_CATEGORY_UNFINISHED: "未完成测量",
    }
)
UNFINISHED_LOAD_KEY = "unfinished_measurements"
UNFINISHED_LOAD_LABEL = "未完成测量"

__all__ = [
    "LOAD_CATEGORIES",
    "LOAD_CATEGORY_CALIBRATION",
    "LOAD_CATEGORY_FORMAL_RESULT",
    "LOAD_CATEGORY_LABELS",
    "LOAD_CATEGORY_UNFINISHED",
    "LoadCategory",
    "LoadTarget",
    "UNFINISHED_LOAD_KEY",
    "UNFINISHED_LOAD_LABEL",
    "load_tooltip",
    "selection_source_text",
    "unfinished_load_target",
    "build_load_categories",
]


@dataclass(frozen=True)
class LoadTarget:
    """一个可加载的数据来源：键、按钮文案与当前已选来源（未选择为 ``None``）。"""

    key: str
    label: str
    source: str | None = None
    category: str = LOAD_CATEGORY_CALIBRATION

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not self.key.strip():
            raise ValueError("加载数据键不能为空")
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError("加载数据按钮文案不能为空")
        if self.source is not None and not isinstance(self.source, str):
            raise TypeError("加载数据来源说明必须是字符串或 None")
        if self.category not in LOAD_CATEGORIES:
            raise ValueError(f"未知的加载来源分类: {self.category!r}")


def unfinished_load_target(source: str | None = None) -> LoadTarget:
    """「未完成测量」分类入口目标（独立于校准选择键）。"""
    return LoadTarget(
        UNFINISHED_LOAD_KEY,
        UNFINISHED_LOAD_LABEL,
        source,
        category=LOAD_CATEGORY_UNFINISHED,
    )


@dataclass(frozen=True)
class LoadCategory:
    """「加载数据」入口的一类来源；``key`` 在 ``LOAD_CATEGORIES`` 内。"""

    key: str
    label: str
    targets: tuple[LoadTarget, ...] = ()
    selected: bool = False

    def __post_init__(self) -> None:
        if self.key not in LOAD_CATEGORIES:
            raise ValueError(f"未知的加载来源分类: {self.key!r}")
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError("加载分类标题不能为空")
        object.__setattr__(self, "targets", tuple(self.targets))
        for target in self.targets:
            if not isinstance(target, LoadTarget):
                raise TypeError("targets 只能包含 LoadTarget")
        if not isinstance(self.selected, bool):
            raise TypeError("selected 必须是 bool")

    def target_keys(self) -> tuple[str, ...]:
        return tuple(item.key for item in self.targets)


def build_load_categories(
    *,
    calibration_targets: Sequence[LoadTarget] = (),
    formal_result_targets: Sequence[LoadTarget] = (),
    unfinished_target: LoadTarget | None = None,
    selected_category: str = LOAD_CATEGORY_UNFINISHED,
) -> tuple[LoadCategory, LoadCategory, LoadCategory]:
    """构造「加载数据」三类互斥来源；未完成阶段任务绝不进入校准候选。

    - ``calibration``：校准输入（正式线损/驱放结果文件选择）；
    - ``formal_result``：完整结果查看；
    - ``unfinished``：未完成测量（唯一可查看未完成阶段任务摘要的分类）。
    """
    if selected_category not in LOAD_CATEGORIES:
        raise ValueError(f"未知的选中加载分类: {selected_category!r}")
    unfinished = (
        unfinished_target if unfinished_target is not None else unfinished_load_target()
    )
    if unfinished.key != UNFINISHED_LOAD_KEY or unfinished.category != LOAD_CATEGORY_UNFINISHED:
        raise ValueError("未完成测量入口必须使用专用 UNFINISHED_LOAD_KEY 与 unfinished 分类")

    cal_items: list[LoadTarget] = []
    for target in calibration_targets:
        if not isinstance(target, LoadTarget):
            raise TypeError("calibration_targets 只能包含 LoadTarget")
        if target.key == UNFINISHED_LOAD_KEY or target.category == LOAD_CATEGORY_UNFINISHED:
            raise ValueError("未完成测量来源不得混入校准输入候选")
        cal_items.append(
            target
            if target.category == LOAD_CATEGORY_CALIBRATION
            else LoadTarget(target.key, target.label, target.source, LOAD_CATEGORY_CALIBRATION)
        )
    formal_items = [
        target
        for target in formal_result_targets
        if isinstance(target, LoadTarget) and target.key != UNFINISHED_LOAD_KEY
    ]
    return (
        LoadCategory(
            LOAD_CATEGORY_CALIBRATION,
            LOAD_CATEGORY_LABELS[LOAD_CATEGORY_CALIBRATION],
            tuple(cal_items),
            selected_category == LOAD_CATEGORY_CALIBRATION,
        ),
        LoadCategory(
            LOAD_CATEGORY_FORMAL_RESULT,
            LOAD_CATEGORY_LABELS[LOAD_CATEGORY_FORMAL_RESULT],
            tuple(formal_items),
            selected_category == LOAD_CATEGORY_FORMAL_RESULT,
        ),
        LoadCategory(
            LOAD_CATEGORY_UNFINISHED,
            LOAD_CATEGORY_LABELS[LOAD_CATEGORY_UNFINISHED],
            (unfinished,),
            selected_category == LOAD_CATEGORY_UNFINISHED,
        ),
    )


def selection_source_text(selection: Any) -> str | None:
    """把页面保存的选择转成“文件名 + 测量时间”；没有选择时返回 ``None``。

    只读页面已经保存的事实，不读取文件、不解析 JSON；页面与对话框都用这一段
    文案，避免两处各写一套格式。
    """
    filename = getattr(selection, "filename", None)
    if not isinstance(filename, str) or not filename.strip():
        return None
    created_at = getattr(selection, "created_at", None)
    if isinstance(created_at, str) and created_at.strip():
        return f"{filename.strip()}\n测量时间：{created_at.strip()}"
    return filename.strip()


def load_tooltip(targets: Sequence[LoadTarget]) -> str:
    """按钮 tooltip：一个入口下每一类数据当前用的是哪份文件。"""
    lines = ["加载数据"]
    for target in targets:
        source = target.source.strip() if isinstance(target.source, str) else ""
        lines.append(f"{target.label}：{source or '未选择'}")
    return "\n".join(lines)
