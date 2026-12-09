"""历史查看的只读视图模型（不依赖 Qt）。

页面通过这里读取历史列表、选中项和已加载结果：

- 行内只有**结果标识与展示文本**，不暴露文件系统路径；列表来自只读历史查询端口。
- 历史运行摘要（运行/阶段/产物状态）同样在这里转成展示文本：页面不读 manifest、
  不解析运行目录，也不自己推断“能否重新生成”。数据来自应用层的运行摘要端口
  （``RunHistoryServicePort.list_runs()``）。
- 已加载结果只接受历史查询返回的正式结果 DTO；绘图用的频率分组在这里一次性构建，
  页面不再把结果当成 ``Mapping[str, Any]`` 读取。
- 视图模型不写文件、不解析路径、不缓存原始文档，因此历史查看、导出和配置编辑可以
  分别测试。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Protocol

from application.dto import CableLossMeasurementResult, MeasurementResult, normalize_frequency_key
from application.dto.run_history import (
    RunArchiveState,
    RunArtifactSummary,
    RunHistorySummary,
)
from application.ports.gui_data_service import (
    RESULT_SOURCE_RUN,
    RESULT_SOURCE_STAGE,
    LoadedResultDto,
    ResultFileDto,
    ResultQueryPort,
)
from domain.run.models import ArtifactKind, ArtifactStatus, RunStatus
from domain.measurement.values import Frequency

UNREGISTERED_SOURCE_LABEL = "未登记来源"


def result_plot_series(
    result: MeasurementResult,
) -> tuple[dict[str, dict[str, Any]], list[float]]:
    """把正式结果转换为绘图用的按频率分组数据。

    返回 ``(series, frequencies)``：``series`` 的键是规范化频率字符串，值是绘图控件
    需要的 ``sweep_data`` 列；``frequencies`` 是升序频率列表。
    """
    series: dict[str, dict[str, Any]] = {}
    if not isinstance(result, MeasurementResult):
        raise ValueError("绘图数据必须来自正式结果 DTO")
    if isinstance(result, CableLossMeasurementResult):
        for row in result.points:
            key = Frequency.from_document_key(row.frequency_ghz).key
            if key in series:
                raise ValueError(f"重复频率: {key}")
            series[key] = {"sweep_data": {
                name: [value] for name, value in row.cable_losses.to_mapping().items()
            }}
        return series, sorted(float(key) for key in series)
    for frequency, rows in result.sweep_rows().items():
        key = Frequency.from_document_key(frequency).key
        if key in series:
            raise ValueError(f"重复频率: {frequency}")
        columns: dict[str, list[Any]] = {}
        for row in rows:
            for name, value in row.items():
                columns.setdefault(name, []).append(value)
        series[key] = {"sweep_data": columns}
    return series, sorted(float(key) for key in series)


def result_kind(result: MeasurementResult) -> str:
    """返回绘图/报告使用的测量类型标识。"""
    return result.measurement_type_value


def _freeze_series(
    series: Mapping[str, Mapping[str, Any]],
) -> Mapping[str, Mapping[str, tuple[Any, ...]]]:
    """把绘图视图冻结为“映射代理 + 元组”，视图模型缓存不再可被外部改写。"""
    frozen: dict[str, Mapping[str, tuple[Any, ...]]] = {}
    for key, record in series.items():
        columns = record.get("sweep_data") if isinstance(record, Mapping) else None
        columns = columns if isinstance(columns, Mapping) else {}
        frozen[key] = MappingProxyType(
            {name: tuple(values) for name, values in columns.items()}
        )
    return MappingProxyType(frozen)


@dataclass(frozen=True)
class HistoryRow:
    """历史列表的一行：只有结果标识与展示文本，没有文件系统路径。"""

    result_id: str
    filename: str
    file_type: str
    modified_at: datetime
    source: str = RESULT_SOURCE_RUN
    run_id: str | None = None

    @classmethod
    def from_dto(cls, result_file: ResultFileDto) -> "HistoryRow":
        """由历史查询返回的只读行构造；非正式行会被明确拒绝。"""
        if not isinstance(result_file, ResultFileDto):
            raise TypeError("历史行必须来自 ResultFileDto")
        return cls(
            result_id=result_file.result_id,
            filename=result_file.filename,
            file_type=result_file.file_type,
            modified_at=result_file.modified_at,
            source=result_file.source,
            run_id=result_file.run_id,
        )

    @property
    def source_label(self) -> str:
        """来源列：阶段结果与旧运行结果都如实给出产生它的运行。"""
        if self.run_id:
            if self.source == RESULT_SOURCE_STAGE:
                return f"阶段结果 · {self.run_id}"
            if self.source == RESULT_SOURCE_RUN:
                return f"运行 {self.run_id}"
        return UNREGISTERED_SOURCE_LABEL

    @property
    def modified_text(self) -> str:
        return self.modified_at.strftime("%Y-%m-%d %H:%M:%S")


# -- 历史运行摘要的展示文本 -------------------------------------------------

_RUN_STATUS_LABELS = {
    RunStatus.CREATED: "已创建",
    RunStatus.RUNNING: "进行中",
    RunStatus.COMPLETED: "已完成",
    RunStatus.FAILED: "失败",
    RunStatus.CANCELLED: "已停止",
    RunStatus.INTERRUPTED: "已中断",
}
_RUN_STATE_LABELS = {
    RunArchiveState.USABLE: "可用",
    RunArchiveState.INCOMPLETE: "结构不完整",
    RunArchiveState.INVALID: "不可用",
}
_ARTIFACT_KIND_LABELS = {ArtifactKind.CSV: "CSV", ArtifactKind.REPORT: "报告"}
_ARTIFACT_STATUS_LABELS = {
    ArtifactStatus.PENDING: "待生成",
    ArtifactStatus.COMPLETED: "已生成",
    ArtifactStatus.FAILED: "失败",
    ArtifactStatus.NOT_APPLICABLE: "不适用",
}
UNKNOWN_RUN_STATUS_LABEL = "状态未知"


def artifact_kind_text(kind: ArtifactKind) -> str:
    """交付产物类型的中文名；页面与结果文案共用同一份映射。"""
    return _ARTIFACT_KIND_LABELS.get(kind, kind.value)


def artifact_status_text(status: ArtifactStatus) -> str:
    """交付产物状态的中文名。"""
    return _ARTIFACT_STATUS_LABELS.get(status, status.value)



@dataclass(frozen=True)
class RunHistoryRow:
    """历史运行列表的一行：展示文本 + “能否重新生成/删除”的结构化事实。

    视图模型只把 DTO 转成文案，不读取 manifest、不判断文件是否存在：``can_regenerate``
    与 ``can_delete`` 直接来自 :class:`application.dto.run_history.RunHistorySummary`。
    """

    run_id: str
    created_at: datetime
    state: RunArchiveState
    run_status_text: str
    stage_text: str
    result_text: str
    artifact_text: str
    problem_text: str = ""
    can_regenerate: bool = False
    #: 是否存在需要历史页自动补生成的产物（文件缺失或失败）。
    needs_repair: bool = False
    # 删除只跟随“不是进行中”：终态、损坏与结构不完整的运行都允许用户清理；
    # 进行中的运行目录可能仍在写入，页面与应用层都不允许删除。
    can_delete: bool = True

    @classmethod
    def from_summary(cls, summary: RunHistorySummary) -> "RunHistoryRow":
        """由应用层的运行摘要构造；非正式 DTO 会被明确拒绝。"""
        if not isinstance(summary, RunHistorySummary):
            raise TypeError("历史运行行必须来自 RunHistorySummary")
        return cls(
            run_id=summary.run_id,
            created_at=summary.created_at,
            state=summary.state,
            run_status_text=_run_status_text(summary),
            stage_text=_stage_text(summary),
            result_text=f"{summary.result_count} 个正式结果",
            artifact_text=_artifact_text(summary),
            problem_text=_problem_text(summary),
            can_regenerate=summary.can_regenerate,
            needs_repair=summary.needs_repair,
            can_delete=summary.run_status is not RunStatus.RUNNING,
        )

    @property
    def created_text(self) -> str:
        return self.created_at.strftime("%Y-%m-%d %H:%M:%S")

    @property
    def state_text(self) -> str:
        return _RUN_STATE_LABELS[self.state]

    @property
    def status_text(self) -> str:
        """运行状态；不可用时同时给出可用性，避免“已完成”看起来仍可浏览。"""
        if self.state is RunArchiveState.USABLE:
            return self.run_status_text
        return f"{self.run_status_text}（{self.state_text}）"

    @property
    def browsable(self) -> bool:
        return self.state.browsable


def _run_status_text(summary: RunHistorySummary) -> str:
    if summary.run_status is None:
        return UNKNOWN_RUN_STATUS_LABEL
    return _RUN_STATUS_LABELS.get(summary.run_status, summary.run_status.value)


def _stage_text(summary: RunHistorySummary) -> str:
    if not summary.stages:
        return "—"
    return f"{summary.finished_stages}/{summary.total_stages} 已完成"


def _artifact_text(summary: RunHistorySummary) -> str:
    if not summary.artifacts:
        return "无交付产物"
    return "、".join(_artifact_entry_text(item) for item in summary.artifacts)


def _artifact_entry_text(item: RunArtifactSummary) -> str:
    """单个产物的展示文本；登记为已生成但文件不在时如实追加“文件缺失”。"""
    text = f"{artifact_kind_text(item.kind)} {artifact_status_text(item.status)}"
    if item.missing:
        text += "（文件缺失）"
    return text


def _problem_text(summary: RunHistorySummary) -> str:
    """说明列：运行级阻塞原因 + 缺失/失败产物的原因。

    失败原因来自 manifest 登记的错误文本，缺失来自适配器对运行目录的存在性诊断，
    两者都只作为纯文本展示；页面不据此判断文件状态，也不提供原地重写。
    """
    parts = [summary.problem] if summary.problem else []
    parts.extend(
        f"{artifact_kind_text(item.kind)} 已生成但文件缺失，"
        f"系统会用已保存的正式结果尝试自动补生成"
        for item in summary.missing_artifacts
    )
    parts.extend(
        f"{artifact_kind_text(item.kind)} 失败: {item.error or '未记录原因'}"
        for item in summary.failed_artifacts
    )
    return "；".join(parts)


@dataclass(frozen=True)
class LoadedHistoryResult:
    """一条已加载的历史结果：结果标识、正式 DTO 与**不可变**绘图视图。

    ``result_id`` 保留历史查询返回的结果标识，页面因此不需要“最新结果”这类隐式来源：
    任何基于已加载结果的动作都能追溯到明确的运行与结果（报告副本即按它执行）。

    ``series`` 是冻结结构（映射代理 + 元组），调用方无法通过它改动视图模型缓存；
    需要可变副本（绘图控件、聊天上下文）时使用 :meth:`series_snapshot` 或
    :meth:`sweep_data_at`，它们每次返回新的列表副本。
    """

    result_id: str
    filename: str
    result: MeasurementResult
    series: Mapping[str, Mapping[str, tuple[Any, ...]]]
    frequencies: tuple[float, ...]

    @property
    def kind(self) -> str:
        return result_kind(self.result)

    @property
    def label(self) -> str:
        if isinstance(self.result, CableLossMeasurementResult):
            return "线损测量"
        return "功放测试" if self.result.is_amplifier else "驱动映射"

    def columns_at(self, index: int) -> Mapping[str, tuple[Any, ...]] | None:
        """返回指定频率的冻结列；越界或缺少频率时返回 ``None``。"""
        if not 0 <= index < len(self.frequencies):
            return None
        key = normalize_frequency_key(self.frequencies[index])
        return self.series.get(key) if key else None

    def compression_target_at(self, index: int) -> tuple[float | None, str | None]:
        """Return the archived target inputs for the displayed (sorted) frequency."""
        if not self.result.is_amplifier or not 0 <= index < len(self.frequencies):
            return None, None
        frequency = self.frequencies[index]
        for row in self.result.frequencies:
            if Frequency.from_document_key(row.frequency_ghz).ghz == frequency:
                return row.small_signal_gain_db, row.compression_type
        return None, None

    def sweep_data_at(self, index: int) -> dict[str, list[Any]] | None:
        """返回指定频率的 ``sweep_data`` 可变副本；越界时返回 ``None``。"""
        columns = self.columns_at(index)
        if columns is None:
            return None
        return {name: list(values) for name, values in columns.items()}

    def plot_record(self, index: int) -> dict[str, Any] | None:
        """返回绘图控件需要的 ``{"frequency", "sweep_data"}`` 新副本。"""
        sweep_data = self.sweep_data_at(index)
        if sweep_data is None:
            return None
        if isinstance(self.result, CableLossMeasurementResult):
            curves = {f"cable{i}": ([], []) for i in range(1, 5)}
            for frequency in self.frequencies:
                columns = self.series[normalize_frequency_key(frequency)]
                for name, (xs, ys) in curves.items():
                    if name in columns:
                        xs.append(frequency)
                        ys.append(columns[name][0])
            return {"frequency": self.frequencies[index], "series": curves,
                    "marker_frequency": self.frequencies[index]}
        return {"frequency": self.frequencies[index], "sweep_data": sweep_data}

    def series_snapshot(self) -> dict[str, dict[str, Any]]:
        """返回整份绘图视图的可变副本（按频率分组），不共享内部结构。"""
        return {
            key: {"sweep_data": {name: list(values) for name, values in columns.items()}}
            for key, columns in self.series.items()
        }


class RunSummarySource(Protocol):
    """历史运行摘要来源（由 ``application.run_history_service.RunHistoryService`` 提供）。"""

    def list_runs(self) -> tuple[RunHistorySummary, ...]: ...


class HistoryViewModel:
    """只读历史视图模型：结果列表、运行摘要、选中项、已加载结果与频率浏览。

    视图模型不持有 Qt 控件，也不接收路径：结果列表来自
    ``ResultQueryPort.list_results()``，运行摘要来自 ``RunSummarySource.list_runs()``，
    加载只经过 ``load()``。
    """

    def __init__(
        self,
        query: ResultQueryPort | None = None,
        *,
        runs: RunSummarySource | None = None,
    ):
        self.query = query
        self._rows: tuple[HistoryRow, ...] = ()
        self._selected_index: int | None = None
        self._loaded: LoadedHistoryResult | None = None
        self._frequency_index = 0
        # 历史运行摘要来源是可选依赖：可视化页只需要结果列表，历史管理页两者都要。
        self.run_source = runs
        self._run_rows: tuple[RunHistoryRow, ...] = ()
        # 运行表格支持多选：``_selected_run_indices`` 是删除动作的完整选择，
        # ``_selected_run_index`` 只是其中“当前行”，供打开/重新生成等单运行动作使用。
        self._selected_run_indices: tuple[int, ...] = ()
        self._selected_run_index: int | None = None

    # -- 列表 ---------------------------------------------------------------

    @property
    def rows(self) -> tuple[HistoryRow, ...]:
        """当前历史列表（只读）。"""
        return self._rows

    def list_rows(
        self, query: ResultQueryPort | None = None
    ) -> tuple[HistoryRow, ...]:
        """读取并转换列表，不修改任何 GUI 状态；可由后台 worker 调用。"""
        source = self.query if query is None else query
        if source is None:
            raise RuntimeError("未配置历史结果查询，无法读取结果列表")
        return tuple(HistoryRow.from_dto(row) for row in source.list_results())

    def apply_rows(
        self,
        rows: Iterable[HistoryRow],
        *,
        selected_index: int | None = None,
    ) -> tuple[HistoryRow, ...]:
        """GUI 线程应用不可变行；未指定选择时保留仍存在的原选择。"""
        self._rows = tuple(rows)
        index = self._selected_index if selected_index is None else selected_index
        self._selected_index = index if self.row_at(index) is not None else None
        return self._rows

    def reload(self) -> tuple[HistoryRow, ...]:
        """同步兼容入口：先读取，再应用列表与选择清理。"""
        return self.apply_rows(self.list_rows())

    def reset_results(self) -> None:
        """丢弃当前结果列表与选中行（历史查询失败后的状态对齐）。

        读取失败时页面会清空结果表格；如果视图模型仍保留旧行，``select()`` 仍能按
        旧索引取到用户已经看不见的结果。列表与选择必须一起丢弃，页面才只有一份事实。
        """
        self._rows = ()
        self._selected_index = None

    def row_at(self, index: int | None) -> HistoryRow | None:
        if not isinstance(index, int) or isinstance(index, bool):
            return None
        if 0 <= index < len(self._rows):
            return self._rows[index]
        return None

    def select(self, index: int | None) -> HistoryRow | None:
        """选中一行；非法或空行索引会清空选择。"""
        row = self.row_at(index)
        self._selected_index = None if row is None else index
        return row

    @property
    def selected_index(self) -> int | None:
        return self._selected_index

    @property
    def selected(self) -> HistoryRow | None:
        return self.row_at(self._selected_index)

    # -- 运行摘要 -----------------------------------------------------------

    @property
    def run_rows(self) -> tuple[RunHistoryRow, ...]:
        """当前历史运行列表（只读）。"""
        return self._run_rows

    def list_run_rows(
        self, runs: RunSummarySource | None = None
    ) -> tuple[RunHistoryRow, ...]:
        """读取并转换运行摘要，不修改任何 GUI 状态；可由后台 worker 调用。"""
        source = self.run_source if runs is None else runs
        if source is None:
            raise RuntimeError("未配置历史运行摘要来源，无法读取运行列表")
        return tuple(RunHistoryRow.from_summary(summary) for summary in source.list_runs())

    def apply_run_rows(self, rows: Iterable[RunHistoryRow]) -> tuple[RunHistoryRow, ...]:
        """GUI 线程应用不可变运行行，并按运行标识保留仍存在的选择。

        选择按**运行标识**而不是旧行号保留：刷新期间运行可能被删除或重新排序，
        按索引保留会把选择悄悄挪到另一条运行上。
        """
        selected_ids = {row.run_id for row in self.selected_runs}
        self._run_rows = tuple(rows)
        self._selected_run_indices = tuple(
            index
            for index, row in enumerate(self._run_rows)
            if row.run_id in selected_ids
        )
        self._selected_run_index = (
            self._selected_run_indices[0] if self._selected_run_indices else None
        )
        return self._run_rows

    def reload_runs(self) -> tuple[RunHistoryRow, ...]:
        """同步兼容入口：先读取运行摘要，再应用列表与按标识清理后的选择。"""
        return self.apply_run_rows(self.list_run_rows())

    def reset_runs(self) -> None:
        """丢弃当前运行摘要与选中运行（运行摘要读取失败后的状态对齐）。

        运行表格被清空后，视图模型若保留旧摘要，``run_row()`` 仍会拿陈旧数据给另存为
        做可用性判定，出现“表格里看不到这次运行，另存为却按它放行/拒绝”的分裂。
        """
        self._run_rows = ()
        self._selected_run_indices = ()
        self._selected_run_index = None

    def run_row(self, run_id: str | None) -> RunHistoryRow | None:
        """按运行标识查找当前列表中的运行摘要。

        另存为按“结果所属的运行”判定可用性，而不是按运行表格里的当前选中行：
        两者可能指向不同运行。标识缺失或该运行不在列表里都返回 ``None``，由调用方
        决定拒绝还是放行。
        """
        if not isinstance(run_id, str) or not run_id.strip():
            return None
        for row in self._run_rows:
            if row.run_id == run_id:
                return row
        return None

    def run_at(self, index: int | None) -> RunHistoryRow | None:
        if not isinstance(index, int) or isinstance(index, bool):
            return None
        if 0 <= index < len(self._run_rows):
            return self._run_rows[index]
        return None

    def select_runs(
        self, indices: Iterable[int] | None
    ) -> tuple[RunHistoryRow, ...]:
        """选中多行运行；非法索引与重复索引会被忽略，空输入清空选择。"""
        normalized: list[int] = []
        if indices is None or isinstance(indices, (str, bytes)):
            indices = ()
        for index in indices:
            if index in normalized or self.run_at(index) is None:
                continue
            normalized.append(index)
        self._selected_run_indices = tuple(normalized)
        self._selected_run_index = normalized[0] if normalized else None
        return self.selected_runs

    def select_run(self, index: int | None) -> RunHistoryRow | None:
        """推进单个“当前运行”；非法或空行索引会清空选择。

        补生成只作用于一条运行。如果该行已经在多选集合里，只更新当前行，
        不破坏用户为删除而做的多选；否则把选择收敛为这一行。
        """
        row = self.run_at(index)
        if row is None:
            self.select_runs(())
            return None
        if index not in self._selected_run_indices:
            self.select_runs((index,))
        self._selected_run_index = index
        return row

    @property
    def selected_run_indices(self) -> tuple[int, ...]:
        """当前运行表格的多选行索引（按表格顺序）。"""
        return self._selected_run_indices

    @property
    def selected_run_index(self) -> int | None:
        return self._selected_run_index

    @property
    def selected_runs(self) -> tuple[RunHistoryRow, ...]:
        """当前多选的运行摘要；删除动作只认这一份选择。"""
        rows = (self.run_at(index) for index in self._selected_run_indices)
        return tuple(row for row in rows if row is not None)

    @property
    def selected_run(self) -> RunHistoryRow | None:
        return self.run_at(self._selected_run_index)

    # -- 加载 ---------------------------------------------------------------

    def show(
        self, loaded: LoadedResultDto, *, expected_result_id: str | None = None
    ) -> LoadedHistoryResult:
        """登记一条已加载的正式结果，并切回第一个频率。

        异步调用方传入冻结的 ``expected_result_id``，身份不符的 DTO 不得落地。
        """
        if not isinstance(loaded, LoadedResultDto):
            raise TypeError("历史加载必须返回 LoadedResultDto")
        if expected_result_id is not None and loaded.result_id != expected_result_id:
            raise ValueError("历史加载返回了其他结果的数据")
        series, frequencies = result_plot_series(loaded.result)
        if not frequencies:
            raise ValueError("未找到有效的频率数据")
        self._loaded = LoadedHistoryResult(
            result_id=loaded.result_id,
            filename=loaded.filename,
            result=loaded.result,
            series=_freeze_series(series),
            frequencies=tuple(frequencies),
        )
        self._frequency_index = 0
        return self._loaded

    def load_selected(self) -> LoadedHistoryResult:
        """读取当前选中的历史结果；未选中时抛出 ``ValueError``。"""
        row = self.selected
        if row is None:
            raise ValueError("请先在历史列表中选择一条结果")
        if self.query is None:
            raise RuntimeError("未配置历史结果查询，无法加载结果")
        return self.show(self.query.load(row.result_id), expected_result_id=row.result_id)

    def clear(self) -> None:
        """清空已加载结果，回到“未加载数据”状态。"""
        self._loaded = None
        self._frequency_index = 0

    @property
    def loaded(self) -> LoadedHistoryResult | None:
        return self._loaded

    # -- 频率浏览 -----------------------------------------------------------

    @property
    def frequency_count(self) -> int:
        return 0 if self._loaded is None else len(self._loaded.frequencies)

    @property
    def frequency_index(self) -> int:
        return self._frequency_index

    @property
    def current_frequency(self) -> float | None:
        loaded = self._loaded
        if loaded is None or not loaded.frequencies:
            return None
        return loaded.frequencies[self._frequency_index]

    @property
    def current_series(self) -> dict[str, list[Any]] | None:
        """当前频率的 ``sweep_data`` 副本；每次访问都返回新列表。"""
        if self._loaded is None:
            return None
        return self._loaded.sweep_data_at(self._frequency_index)

    @property
    def has_previous(self) -> bool:
        return self._frequency_index > 0

    @property
    def has_next(self) -> bool:
        return self._frequency_index < self.frequency_count - 1

    def previous_frequency(self) -> bool:
        """切到更低频率；已在第一个频率时返回 ``False``。"""
        if not self.has_previous:
            return False
        self._frequency_index -= 1
        return True

    def next_frequency(self) -> bool:
        """切到更高频率；已在最后一个频率时返回 ``False``。"""
        if not self.has_next:
            return False
        self._frequency_index += 1
        return True

    def select_frequency(self, index: int) -> bool:
        """直接切到指定频率索引；越界返回 ``False``，不抛异常打断点击。"""
        if isinstance(index, bool) or not isinstance(index, int):
            raise TypeError("频率索引必须是整数")
        if not 0 <= index < self.frequency_count:
            return False
        self._frequency_index = index
        return True


__all__ = [
    "HistoryRow",
    "HistoryViewModel",
    "LoadedHistoryResult",
    "RunHistoryRow",
    "RunSummarySource",
    "UNKNOWN_RUN_STATUS_LABEL",
    "artifact_kind_text",
    "artifact_status_text",
    "result_kind",
    "result_plot_series",
]
