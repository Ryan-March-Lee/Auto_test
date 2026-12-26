"""双端测量页共用的校准选择与启动输入快照（PG-05 E2）。

Widgets 的三个测量页与独立 QML 会话都要回答同一组问题：

- 用户显式选择了哪些上游阶段结果；
- “加载数据”入口当前列出哪些来源、显示什么来源文案；
- 缺哪一项必需输入、提示文案怎么写；
- 本次启动请求冻结哪些路径与选择时文件摘要。

本模块把这些问题收敛成**一份实现**：:class:`CalibrationSelection` 只保存用户显式
选择的事实（``StageResultSelection``），:meth:`CalibrationSelection.launch_inputs`
生成启动输入快照，页面只读取快照，不再各自拼路径、摘要或补提示。

校准选择是纯数据：本模块不导入 Qt、不打开文件选择器、不读文件，也不校验文件内容。
文件兼容性、阶段边界与摘要复核仍由应用层在启动前完成；``sha256``/``size_bytes``
只是“选择那一刻”的文件事实，页面不自行计算摘要。

驱动模式是页面专属输入：无驱放模式保留已有的映射选择，但生成启动快照与加载目标时
省略该输入（见 :meth:`CalibrationSelection.launch_inputs`）。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any

from application.dto.measurement_requests import StageResultDigest

from .load_target_model import (
    LOAD_CATEGORY_CALIBRATION,
    LoadTarget,
    build_load_categories,
    load_tooltip,
    selection_source_text,
    unfinished_load_target,
)
from .measurement_console_model import (
    CheckState,
    ConsoleCheck,
    input_check,
)
from .measurement_state import StageResultSelection

#: 校准输入的稳定键；页面、加载入口与启动快照共用。
CABLE_LOSS_KEY = "cable_loss"
DRIVER_MAPPING_KEY = "driver_mapping"
CALIBRATION_KEYS = (CABLE_LOSS_KEY, DRIVER_MAPPING_KEY)

#: “加载数据”入口每一类校准输入的按钮文案。
CALIBRATION_LOAD_LABELS = MappingProxyType(
    {
        CABLE_LOSS_KEY: "线损数据",
        DRIVER_MAPPING_KEY: "驱放数据",
    }
)

#: 缺失必需输入时用户看到的名称。
CALIBRATION_INPUT_LABELS = MappingProxyType(
    {
        CABLE_LOSS_KEY: "线损测量结果",
        DRIVER_MAPPING_KEY: "驱动映射测量结果",
    }
)

#: 控制台在无驱放模式下对映射输入给出的说明（不当作必需输入）。
DRIVER_UNUSED_DETAIL = "无驱放模式不使用"


def _require_key(key: Any) -> str:
    if not isinstance(key, str):
        raise TypeError("校准输入键必须是字符串")
    if key not in CALIBRATION_KEYS:
        raise ValueError(f"未知的校准输入: {key!r}")
    return key


def _require_mode(requires_driver_mapping: Any) -> bool:
    if not isinstance(requires_driver_mapping, bool):
        raise TypeError("requires_driver_mapping 必须是 bool")
    return requires_driver_mapping


@dataclass(frozen=True)
class LaunchInputSnapshot:
    """一次启动请求冻结的校准输入；直接映射 ``StartMeasurementRequest`` 字段。"""

    cable_loss_path: str | None = None
    driver_mapping_path: str | None = None
    cable_loss_digest: StageResultDigest | None = None
    driver_mapping_digest: StageResultDigest | None = None

    def __post_init__(self) -> None:
        for path_name, digest_name in (
            ("cable_loss_path", "cable_loss_digest"),
            ("driver_mapping_path", "driver_mapping_digest"),
        ):
            path = getattr(self, path_name)
            if path is not None:
                if not isinstance(path, str):
                    raise TypeError(f"{path_name} 必须是字符串或 None")
                if not path.strip():
                    raise ValueError(f"{path_name} 不能为空")
            digest = getattr(self, digest_name)
            if digest is not None and not isinstance(digest, StageResultDigest):
                raise TypeError(f"{digest_name} 必须是 StageResultDigest 或 None")
            if (path is None) != (digest is None):
                raise ValueError(
                    f"{digest_name} 必须与 {path_name} 同时给出或同时省略"
                )

    def request_fields(self) -> dict[str, str | StageResultDigest | None]:
        """``StartMeasurementRequest.from_session`` 的校准输入关键字参数。"""
        return {
            "cable_loss_path": self.cable_loss_path,
            "driver_mapping_path": self.driver_mapping_path,
            "cable_loss_digest": self.cable_loss_digest,
            "driver_mapping_digest": self.driver_mapping_digest,
        }

    def digest_for(self, key: str) -> StageResultDigest | None:
        """按校准输入键读取摘要；未参与本次启动时返回 ``None``。"""
        _require_key(key)
        return getattr(self, f"{key}_digest")

    def path_for(self, key: str) -> str | None:
        """按校准输入键读取路径；未参与本次启动时返回 ``None``。"""
        _require_key(key)
        return getattr(self, f"{key}_path")


@dataclass(frozen=True)
class CalibrationSelection:
    """页面上用户显式选择的校准输入；两类输入互不覆盖。"""

    cable_loss: StageResultSelection | None = None
    driver_mapping: StageResultSelection | None = None

    def __post_init__(self) -> None:
        for name in ("cable_loss", "driver_mapping"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, StageResultSelection):
                raise TypeError(f"{name} 必须是 StageResultSelection 或 None")

    # ---- 选择事实 ----

    def selection(self, key: str) -> StageResultSelection | None:
        """按校准输入键读取当前选择；未选择时为 ``None``。"""
        return getattr(self, _require_key(key))

    def is_selected(self, key: str) -> bool:
        return self.selection(key) is not None

    def select(
        self, key: str, selection: StageResultSelection | None
    ) -> "CalibrationSelection":
        """返回替换过某一类输入的新状态；其他类的选择保持不变。"""
        if selection is not None and not isinstance(selection, StageResultSelection):
            raise TypeError("selection 必须是 StageResultSelection 或 None")
        return replace(self, **{_require_key(key): selection})

    def record(
        self,
        key: str,
        *,
        path: str,
        filename: str,
        created_at: str,
        sha256: str,
        size_bytes: int,
    ) -> "CalibrationSelection":
        """把窗口交回的选择事实写进状态；摘要只在这里生成一次。"""
        _require_key(key)
        selection = StageResultSelection(
            path=path,
            filename=filename,
            created_at=created_at,
            digest=StageResultDigest(sha256=sha256, size_bytes=size_bytes),
        )
        return self.select(key, selection)

    # ---- 页面规则 ----

    def load_targets(
        self,
        *,
        requires_driver_mapping: bool,
        include_unfinished: bool = False,
        unfinished_source: str | None = None,
    ) -> tuple[LoadTarget, ...]:
        """当前驱动模式下“加载数据”列出的来源与已选文案。

        ``CalibrationSelection`` 只保存校准输入事实；默认 ``include_unfinished=False``
        保持原有校准来源列表。显式传入 ``include_unfinished=True`` 时仅在末尾附加独立的
        「未完成测量」分类入口（``category='unfinished'``，不在 ``CALIBRATION_KEYS`` 内），
        它不会成为 ``select``/``record``/``launch_inputs`` 的校准输入。
        """
        mode = _require_mode(requires_driver_mapping)
        targets = [
            LoadTarget(
                CABLE_LOSS_KEY,
                CALIBRATION_LOAD_LABELS[CABLE_LOSS_KEY],
                selection_source_text(self.cable_loss),
                LOAD_CATEGORY_CALIBRATION,
            )
        ]
        if mode:
            targets.append(
                LoadTarget(
                    DRIVER_MAPPING_KEY,
                    CALIBRATION_LOAD_LABELS[DRIVER_MAPPING_KEY],
                    selection_source_text(self.driver_mapping),
                    LOAD_CATEGORY_CALIBRATION,
                )
            )
        if include_unfinished:
            targets.append(unfinished_load_target(unfinished_source))
        return tuple(targets)

    def load_categories(
        self,
        *,
        requires_driver_mapping: bool,
        unfinished_source: str | None = None,
    ):
        """「加载数据」入口的三类互斥分类（校准输入 / 完整结果 / 未完成测量）。

        校准输入分类只含正式校准来源；未完成阶段任务只通过独立的
        ``unfinished_measurements`` 入口进入「未完成测量」分类，绝不混入校准候选。
        """
        return build_load_categories(
            calibration_targets=self.load_targets(
                requires_driver_mapping=requires_driver_mapping
            ),
            formal_result_targets=self.load_targets(
                requires_driver_mapping=requires_driver_mapping
            ),
            unfinished_target=unfinished_load_target(unfinished_source),
        )

    def load_tooltip(
        self,
        *,
        requires_driver_mapping: bool,
        include_unfinished: bool = False,
        unfinished_source: str | None = None,
    ) -> str:
        """“加载数据”按钮 tooltip；口径与 :meth:`load_targets` 相同。"""
        return load_tooltip(
            self.load_targets(
                requires_driver_mapping=requires_driver_mapping,
                include_unfinished=include_unfinished,
                unfinished_source=unfinished_source,
            )
        )

    def missing_inputs(self, *, requires_driver_mapping: bool) -> tuple[str, ...]:
        """按当前驱动模式返回缺失的必需输入名称；齐备时为空元组。"""
        mode = _require_mode(requires_driver_mapping)
        missing: list[str] = []
        if self.cable_loss is None:
            missing.append(CALIBRATION_INPUT_LABELS[CABLE_LOSS_KEY])
        if mode and self.driver_mapping is None:
            missing.append(CALIBRATION_INPUT_LABELS[DRIVER_MAPPING_KEY])
        return tuple(missing)

    def prompt(
        self, owner: str, *, requires_driver_mapping: bool
    ) -> str | None:
        """启动前提示；``owner`` 是视图自己的称谓（如“驱动映射”“主功放”）。"""
        if not isinstance(owner, str):
            raise TypeError("owner 必须是字符串")
        if not owner.strip():
            raise ValueError("owner 不能为空")
        missing = self.missing_inputs(
            requires_driver_mapping=requires_driver_mapping
        )
        if not missing:
            return None
        return f"请先加载{owner.strip()}使用的" + "和".join(missing)

    def input_checks(
        self,
        *,
        requires_driver_mapping: bool,
        driver_row_when_unused: str | None = None,
    ) -> tuple[ConsoleCheck, ...]:
        """控制台的校准输入检查行；无驱放时映射行可省略或标为可选。"""
        mode = _require_mode(requires_driver_mapping)
        checks = [
            input_check(
                "线损结果", self.cable_loss is not None
            )
        ]
        if mode:
            checks.append(
                input_check(
                    "驱动映射结果", self.driver_mapping is not None
                )
            )
        elif driver_row_when_unused is not None:
            if not isinstance(driver_row_when_unused, str):
                raise TypeError("driver_row_when_unused 必须是字符串或 None")
            checks.append(
                ConsoleCheck(
                    "驱动映射结果",
                    CheckState.OPTIONAL,
                    driver_row_when_unused,
                )
            )
        return tuple(checks)

    def launch_inputs(
        self, *, requires_driver_mapping: bool
    ) -> LaunchInputSnapshot:
        """生成本次启动的输入快照；无驱放时省略映射路径与摘要。"""
        mode = _require_mode(requires_driver_mapping)
        cable = self.cable_loss
        mapping = self.driver_mapping if mode else None
        return LaunchInputSnapshot(
            cable_loss_path=None if cable is None else cable.path,
            driver_mapping_path=None if mapping is None else mapping.path,
            cable_loss_digest=None if cable is None else cable.digest,
            driver_mapping_digest=None if mapping is None else mapping.digest,
        )


__all__ = [
    "CABLE_LOSS_KEY",
    "CALIBRATION_INPUT_LABELS",
    "CALIBRATION_KEYS",
    "CALIBRATION_LOAD_LABELS",
    "DRIVER_MAPPING_KEY",
    "DRIVER_UNUSED_DETAIL",
    "CalibrationSelection",
    "LaunchInputSnapshot",
]
