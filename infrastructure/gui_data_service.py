"""File-backed adapters used by the GUI composition root.

应用配置的写入只有一个入口：:class:`JsonConfigurationAdapter` 把保存委托给配置仓储
（``JsonConfigurationRepository.save_document``），由它统一套用原子 JSON 原语。保存失败
时原配置文件保持不变，写入失败原因原样上抛，清理临时文件失败也不会顶替该原因。

历史查看、导出和报告读取的是正式结果：浏览主来源是独立阶段目录，
``list_results()`` 直接扫描 ``test_results/cable_loss/``、``driver_mapping/``、
``amplifier/`` 并解析正式结果 DTO，``result_id`` 使用 ``stage::<阶段>::<measurement_id>``
编码。旧运行目录里仍保留的完整结果文档通过只读兼容分支继续列出（``result_id`` 为
内部 ``run::<run_id>::<相对路径>``）；运行目录里的阶段结果引用指针不再单独列出，
避免同一条正式结果出现两次。兼容分支读取失败只记录日志，不影响阶段结果浏览。

适配器在读取边界调用唯一解析入口 ``measurement_result_from_document()``，因此上层拿到
的一律是正式结果 DTO；不再扫描 ``test_results/`` 下的旧全局结果文件，也不提供旧历史
回退。逐字节导出使用加载时校验过的那份字节，不会在校验之后重读可能已被替换的文件。
交付产物与阶段结果同目录：查询端口按 ``measurement_id`` 定位
``<id>.csv`` / ``<id>_report.html``，报告定位不再依赖运行目录或历史运行页面。

报告只有一个适配器实现：:meth:`ResultExportAdapter.export_report`。它把归档结果交给
``build_report_result()`` 后再渲染，因此不存在第二个“页面配置 + 生成时刻”的报告入口
（已删除的 ``ReportAdapter``）。
"""

from __future__ import annotations

import hashlib
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Mapping

from application.dto.measurement_results import (
    MeasurementResult,
    MeasurementType,
    measurement_result_filename,
    measurement_result_from_document,
    measurement_type_for_result_type,
)
from application.inputs.result_reading import build_report_result
from application.ports.gui_data_service import (
    RESULT_SOURCE_RUN,
    RESULT_SOURCE_STAGE,
    LoadedResultDto,
    ResultFileDto,
)
from application.ports.run_history import (
    RESULT_TYPE_AMPLIFIER,
    RunHistoryRepository,
    result_type_for_result,
)
from application.ports.result_artifacts import ArtifactGenerationError
from application.ports.stage_artifacts import StageArtifactRepository
from application.ports.stage_result_repository import (
    LoadedStageResult,
    MeasurementStage,
    StageResultEntry,
    StageResultRepository,
)
from application.run_stages import (
    read_stage_result_reference,
    resolve_stage_result_reference,
)
from domain.run.models import ArtifactKind
from analysis.visualization import DataVisualization
from infrastructure.config.json_config_repository import JsonConfigurationRepository
from infrastructure.config.json_io import load_config_file
from infrastructure.filesystem.atomic_json import open_binary_atomic
from infrastructure.filesystem.paths import (
    PathScope,
    PathService,
    is_link_or_junction,
    unique_directory_name,
)


logger = logging.getLogger(__name__)


# 运行目录结果的标识前缀：``run::<run_id>::<运行内相对路径>``。运行标识不允许
# 包含 ``:``，因此编码没有歧义；该编码只在本适配器内部使用，不暴露文件系统路径。
_RUN_RESULT_PREFIX = "run::"
# 阶段目录结果的标识前缀：``stage::<阶段>::<measurement_id>``。测量身份同样不含
# ``:``，编码唯一；阶段目录由仓库按阶段解析，标识本身不携带文件系统路径。
_STAGE_RESULT_PREFIX = "stage::"


def _encode_run_result_id(run_id: str, relative_path: str) -> str:
    return f"{_RUN_RESULT_PREFIX}{run_id}::{relative_path}"


def _decode_run_result_id(result_id: str) -> tuple[str, str] | None:
    if not isinstance(result_id, str) or not result_id.startswith(_RUN_RESULT_PREFIX):
        return None
    run_id, _separator, relative_path = result_id[len(_RUN_RESULT_PREFIX):].partition("::")
    if not run_id or not relative_path:
        return None
    return run_id, relative_path


def _encode_stage_result_id(stage: MeasurementStage, measurement_id: str) -> str:
    return f"{_STAGE_RESULT_PREFIX}{stage.value}::{measurement_id}"


def _decode_stage_result_id(
    result_id: str,
) -> tuple[MeasurementStage, str] | None:
    """把 ``stage::<阶段>::<measurement_id>`` 拆成阶段与测量身份。"""
    if not isinstance(result_id, str) or not result_id.startswith(
        _STAGE_RESULT_PREFIX
    ):
        return None
    stage_text, separator, measurement_id = result_id[
        len(_STAGE_RESULT_PREFIX):
    ].partition("::")
    if not separator or not stage_text or not measurement_id:
        return None
    if ":" in measurement_id:
        return None
    try:
        stage = MeasurementStage(stage_text)
    except ValueError:
        return None
    return stage, measurement_id


def _validated_scope_paths(paths: PathService) -> PathService:
    """校验 Mock 作用域物理隔离；正规数据根保持原样。"""
    if paths.scope is PathScope.SIMULATION_RESUME:
        return paths.require_isolated_simulation_resume()
    if paths.scope is PathScope.SIMULATION:
        return paths.require_isolated_simulation_legacy()
    return paths


def _stage_directory(paths: PathService, stage: MeasurementStage) -> Path:
    """返回阶段正式结果目录；产物与正式结果同目录。"""
    directories = {
        MeasurementStage.CABLE_LOSS: paths.cable_loss_results_dir,
        MeasurementStage.DRIVER_MAPPING: paths.driver_mapping_results_dir,
        MeasurementStage.AMPLIFIER: paths.amplifier_results_dir,
    }
    return directories[stage]


def _stage_result_path(
    paths: PathService, stage: MeasurementStage, measurement_id: str
) -> Path:
    """由阶段与测量身份定位阶段目录内的正式结果文件。

    路径只用于把结果标识交给阶段结果仓库：仓库仍会展开符号链接、校验它们直接位于
    阶段目录内，并按正式 DTO、状态与身份重新读取，因此这里不承担任何读取语义。
    """
    return _stage_directory(paths, stage) / measurement_result_filename(measurement_id)


# 列表排序/时间展示使用的固定纪元：与日期相减得到秒数，避免 ``datetime.timestamp()``
# 在 Windows 上对 ``0001-01-01`` 这类合法但极端的日期抛 ``OSError``。
_SORT_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _stage_result_modified_at(entry: StageResultEntry) -> datetime:
    """把阶段结果的保存时间转成列表展示用时间，解析失败时退回文件修改时间。"""
    try:
        moment = datetime.fromisoformat(entry.created_at)
    except (TypeError, ValueError):
        logger.debug("阶段结果保存时间无法解析 %s: %r", entry.path, entry.created_at)
        try:
            return datetime.fromtimestamp(entry.path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            return _SORT_EPOCH
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def _utc_seconds(moment: datetime) -> float:
    """把日期折算成相对固定 UTC 纪元的秒数，失败时返回 ``-inf``。

    不使用 ``datetime.timestamp()``：该调用在 Windows 上对 ``0001-01-01`` 这类合法
    但极端的日期会抛 ``OSError``，让整轮列举或排序失败。无时区时间按 UTC 解释，
    因此排序结果不依赖本机时区或夏令时。
    """
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    try:
        return (moment.astimezone(timezone.utc) - _SORT_EPOCH).total_seconds()
    except (OverflowError, OSError, ValueError):
        return float("-inf")


def _result_sort_key(row: ResultFileDto) -> float:
    """按时间从新到旧排序；极端日期不会让排序失败。"""
    return _utc_seconds(row.modified_at)


def _verified_stage_bytes(loaded: LoadedStageResult) -> bytes:
    """返回与已校验阶段结果对应的原始字节，供逐字节导出使用。

    端口实现随加载结果给出解析用的同一份字节时直接复用，导出内容与 DTO、摘要必然
    一致。实现没有提供字节时只能重读文件，但必须再用加载时登记的摘要与大小复核；
    文件在校验之后被替换就明确失败，不能把未经校验的新内容导出成已加载的结果。
    """
    if loaded.raw_bytes is not None:
        return loaded.raw_bytes
    try:
        raw = loaded.path.read_bytes()
    except OSError as error:
        raise ValueError(
            f"无法重新读取阶段结果 {loaded.path}: {error}"
        ) from error
    if (
        len(raw) != loaded.size_bytes
        or hashlib.sha256(raw).hexdigest() != loaded.sha256
    ):
        raise ValueError(
            "阶段结果文件在加载之后发生变化，无法按已校验内容导出: "
            f"{loaded.path}"
        )
    return raw


class JsonConfigurationAdapter:
    """应用配置文件的读写适配器（配置保存的唯一对外入口）。

    适配器只把“当前配置文件路径”绑定到配置仓储上，本身不掌握文件打开模式、序列化
    格式或临时文件策略：

    - 读取委托 :func:`infrastructure.config.json_io.load_config_file`（与启动器、校验
      入口同一个读取边界）；
    - 写入委托
      :meth:`infrastructure.config.json_config_repository.JsonConfigurationRepository.save_document`，
      即“同目录唯一临时文件 -> flush/fsync -> 原子替换”的唯一正式写入口。因此序列化
      失败、fsync 失败或替换失败时，磁盘上仍是上一次成功保存的完整配置，既不会被截断
      成半份 JSON，也不会出现半份新配置；清理临时文件失败只写日志，**不会**顶替真正的
      写入失败原因，调用方拿到的始终是可直接呈现给用户的原始异常。

    这里刻意不合并用途不同的 JSON 持久化：运行目录快照（``runs/<run_id>/config.json``
    与 manifest）由运行仓储负责，适配器不写任何运行目录，也不从运行目录读取配置。
    """

    def __init__(self, path: PathService | Path):
        self.path = path.config_file if isinstance(path, PathService) else Path(path)
        self.repository = JsonConfigurationRepository()

    def load(self):
        return load_config_file(self.path)

    def save(self, configuration: Mapping[str, Any]) -> None:
        """保存正式配置：只做委托，写入格式与失败语义由配置仓储决定。"""
        self.repository.save_document(self.path, configuration)


class ResultQueryAdapter:
    """只读的正式结果查询与显式阶段文件加载适配器。

    浏览主来源是独立阶段目录：``list_results()`` 扫描三类阶段目录并经阶段结果仓库
    解析正式结果 DTO，新结果标识为 ``stage::<阶段>::<measurement_id>``；旧运行目录
    里仍保留的完整结果文档通过只读兼容分支继续列出，运行目录里的阶段结果引用指针
    不重复列出。``load()`` / ``read_bytes()`` 同时接受两种标识。

    用户显式选择阶段文件时，``load_stage_result()`` 只加载调用方给出的路径，不扫描
    目录、不选择最新文件，也不回退到其它结果。返回结果均解析为正式结果 DTO。
    """

    _LABELS = {
        "cable_loss": "线损数据",
        "driver_power_mapping": "驱动映射",
        "amplifier_measurement": "功放测试",
    }

    def __init__(
        self,
        paths: PathService,
        *,
        run_history: RunHistoryRepository,
        stage_results: StageResultRepository | None = None,
        stage_artifacts: StageArtifactRepository | None = None,
        additional_scopes: tuple[Mapping[str, Any], ...] = (),
    ):
        self.paths = _validated_scope_paths(paths)
        self.run_history = run_history
        # 引用解析必须经过阶段结果仓库（端口实现由组装层注入）。省略时只能读取旧运行
        # 目录里的完整结果文档：遇到阶段结果引用会明确失败，绝不退回引用文档本身。
        self.stage_results = stage_results
        # 阶段交付产物定位由组装层注入（与本适配器不写运行快照的边界一致）：目录
        # 边界、身份派生文件名与“普通文件”判断只由该端口实现一次。
        self.stage_artifacts = stage_artifacts
        self._scopes: list[dict[str, Any]] = [
            {
                "paths": self.paths,
                "run_history": run_history,
                "stage_results": stage_results,
                "stage_artifacts": stage_artifacts,
            }
        ]
        for item in additional_scopes:
            scope_paths = item.get("paths")
            scope_history = item.get("run_history")
            if not isinstance(scope_paths, PathService) or scope_history is None:
                raise TypeError("附加结果范围必须提供 paths 与 run_history")
            validated_scope_paths = _validated_scope_paths(scope_paths)
            self._scopes.append(
                {
                    "paths": validated_scope_paths,
                    "run_history": scope_history,
                    "stage_results": item.get("stage_results"),
                    "stage_artifacts": item.get("stage_artifacts"),
                }
            )

    # -- 列表 ---------------------------------------------------------------

    def list_results(self) -> list[ResultFileDto]:
        """列出三类阶段正式结果与旧运行目录兼容结果，按保存时间从新到旧。

        阶段目录是浏览主来源：三类目录分别经阶段结果仓库列举并解析，损坏、未完成、
        类型不匹配的文件由仓库跳过。旧运行目录只补上仍完整的正式结果文档；运行目录
        里的阶段结果引用指针由阶段目录列表覆盖，不再重复出现。单个阶段或旧运行目录
        读取失败只记录日志，不影响其余结果——阶段结果不因为运行目录不可读而消失。
        """
        rows = self._list_stage_results()
        try:
            rows.extend(self._list_run_results())
        except (OSError, ValueError) as error:
            # 兼容分支只补充旧运行文档；枚举运行根目录失败不能拖垮阶段结果浏览。
            logger.warning("跳过无法列出的旧运行目录结果: %s", error)
        return sorted(rows, key=_result_sort_key, reverse=True)

    def _list_stage_results(self) -> list[ResultFileDto]:
        """扫描各来源范围的三类阶段目录，把可用正式结果转成列表行。"""
        rows: list[ResultFileDto] = []
        seen_ids: set[str] = set()
        for scope in self._scopes:
            stage_results = scope["stage_results"]
            if stage_results is None:
                continue
            for stage in MeasurementStage:
                try:
                    entries = stage_results.list_results(stage)
                except (OSError, ValueError) as error:
                    logger.warning(
                        "跳过无法列出的阶段目录 %s: %s", stage.value, error
                    )
                    continue
                for entry in entries:
                    if entry.measurement_type is not stage.measurement_type:
                        logger.warning(
                            "跳过类型与阶段不一致的结果 %s: %s != %s",
                            entry.path,
                            entry.measurement_type.value,
                            stage.measurement_type.value,
                        )
                        continue
                    result_id = _encode_stage_result_id(
                        stage, entry.measurement_id
                    )
                    if result_id in seen_ids:
                        continue
                    seen_ids.add(result_id)
                    kind = result_type_for_result(stage.value, entry.path.name)
                    rows.append(
                        ResultFileDto(
                            result_id=result_id,
                            filename=entry.path.name,
                            file_type=self._LABELS.get(kind, kind),
                            modified_at=_stage_result_modified_at(entry),
                            source=RESULT_SOURCE_STAGE,
                            run_id=entry.run_id,
                            source_result=None,
                        )
                    )
        return rows

    def _list_run_results(self) -> list[ResultFileDto]:
        """旧运行目录的只读兼容分支：只列出仍完整的正式结果文档。"""
        rows: list[ResultFileDto] = []
        seen_run_results: set[tuple[str, str]] = set()
        seen_run_ids: set[str] = set()
        for scope in self._scopes:
            history = scope["run_history"]
            try:
                runs = history.list_runs()
            except (OSError, ValueError) as error:
                logger.warning("跳过无法列出的旧运行目录结果: %s", error)
                continue
            for run in runs:
                if run.run_id in seen_run_ids:
                    continue
                seen_run_ids.add(run.run_id)
                if not run.browsable:
                    continue
                try:
                    entries = history.list_results(run.run_id)
                except (OSError, ValueError) as error:
                    logger.warning(
                        "跳过无法列出的运行 %s 的历史结果: %s", run.run_id, error
                    )
                    continue
                for entry in entries:
                    expected = measurement_type_for_result_type(entry.result_type)
                    if expected is None:
                        continue
                    name = Path(entry.result_id).name
                    if (
                        entry.result_type == RESULT_TYPE_AMPLIFIER
                        and name.startswith(f"{RESULT_TYPE_AMPLIFIER}_")
                    ):
                        # 主功放逐频拆分明细采用固定 schema，不是正式测量结果。历史列表
                        # 无需先完整读取、校验路径与摘要再丢弃它们；正式结果读取入口仍
                        # 会拒绝这些文件，兼容分支这里只优化列表，不改变仓储的校验契约。
                        continue
                    key = (run.run_id, entry.result_id)
                    if key in seen_run_results:
                        continue
                    result_id = _encode_run_result_id(run.run_id, entry.result_id)
                    try:
                        document = history.load(run.run_id, entry.result_id)
                    except (OSError, ValueError) as error:
                        logger.warning(
                            "跳过无法校验的运行结果 %s: %s", result_id, error
                        )
                        continue
                    try:
                        if read_stage_result_reference(document) is not None:
                            # 阶段正式结果已由阶段目录列表给出；运行目录里只是引用指针，
                            # 不再以第二个标识重复呈现同一条结果。
                            continue
                    except (TypeError, ValueError) as error:
                        logger.debug(
                            "跳过不可解析的阶段结果引用 %s: %s", result_id, error
                        )
                        continue
                    try:
                        result = measurement_result_from_document(document)
                    except (OSError, ValueError) as error:
                        # 拆分明细等非正式文档属于预期情况，不刷警告。
                        logger.debug("跳过非正式结果文档 %s: %s", result_id, error)
                        continue
                    if result.measurement_type is not expected:
                        logger.warning(
                            "跳过类型与 manifest 登记不一致的结果 %s: %s != %s",
                            result_id,
                            result.measurement_type.value,
                            expected.value,
                        )
                        continue
                    seen_run_results.add(key)
                    rows.append(
                        ResultFileDto(
                            result_id=result_id,
                            filename=Path(entry.result_id).name,
                            file_type=self._LABELS.get(
                                entry.result_type, entry.result_type
                            ),
                            modified_at=entry.modified_at,
                            source=RESULT_SOURCE_RUN,
                            run_id=run.run_id,
                            source_result=entry.result_id,
                        )
                    )
        return rows

    # -- 读取 ---------------------------------------------------------------

    def load(self, result_id: str) -> LoadedResultDto:
        stage_target = _decode_stage_result_id(result_id)
        if stage_target is not None:
            loaded = self._load_stage_by_id(*stage_target)
            return LoadedResultDto(
                result_id,
                loaded.path.name,
                loaded.result,
                run_id=loaded.result.run_id,
                sha256=loaded.sha256,
                size_bytes=loaded.size_bytes,
            )
        run_id, relative_path = self._decode(result_id)
        history, expected = self._run_history_for_result(run_id, relative_path)
        if expected is None:
            raise ValueError(f"结果不是正式测量结果类型: {relative_path}")
        result = self._load_verified(
            run_id, relative_path, expected, history=history
        )
        return LoadedResultDto(
            result_id,
            Path(relative_path).name,
            result,
            run_id=run_id,
            source_result=relative_path,
        )

    def read_bytes(self, result_id: str) -> bytes:
        """逐字节读取结果，供 JSON 导出使用。

        阶段目录结果读取的是权威阶段文件；旧运行结果仍按运行目录读取。运行目录里的
        阶段结果引用继续解析到阶段目录文件，保证导出内容与已校验的正式结果一致。
        """
        stage_target = _decode_stage_result_id(result_id)
        if stage_target is not None:
            return _verified_stage_bytes(self._load_stage_by_id(*stage_target))
        run_id, relative_path = self._decode(result_id)
        history, expected = self._run_history_for_result(run_id, relative_path)
        if expected is None:
            raise ValueError(f"结果不是正式测量结果类型: {relative_path}")
        scope = self._scope_for_history(history)
        document = history.load(run_id, relative_path)
        resolved = resolve_stage_result_reference(
            document, scope.get("stage_results") if scope is not None else self.stage_results
        )
        if resolved is not None:
            return _verified_stage_bytes(resolved)
        return history.read_bytes(run_id, relative_path)

    def _load_stage_by_id(
        self, stage: MeasurementStage, measurement_id: str
    ) -> LoadedStageResult:
        """按阶段标识读取阶段目录中的权威结果。

        标识只给出阶段与测量身份；实际文件路径由阶段目录派生，目录边界、正式 DTO、
        类型、状态与身份仍由阶段结果仓库重新校验。
        """
        any_results = False
        for scope in self._scopes:
            stage_results = scope["stage_results"]
            if stage_results is None:
                continue
            any_results = True
            try:
                path = _stage_result_path(scope["paths"], stage, measurement_id)
            except ValueError as error:
                raise ValueError(
                    f"无效的结果标识: {measurement_id!r}: {error}"
                ) from error
            if path.exists() or path.is_symlink():
                return stage_results.load(stage, path)
        if not any_results:
            raise ValueError("阶段结果仓储未装配，无法读取阶段结果")
        raise ValueError(
            f"阶段结果不存在: {stage.value} · {measurement_id!r}"
        )

    def load_stage_result(
        self, stage: MeasurementStage | str, path: str
    ) -> LoadedResultDto:
        """按用户显式选择的阶段目录文件加载正式结果。

        文件选择器只负责给出路径；阶段目录边界、文件存在性、JSON、正式 DTO、
        类型/状态/身份与 schema 都由阶段结果仓库校验。适配器不扫描目录，也不在
        失败时回退到“最新结果”，因此一次选择只会读取用户选中的那份文件。
        """
        stage_value = MeasurementStage(stage)
        requested = Path(path)
        try:
            resolved_parent = requested.resolve().parent
        except (OSError, RuntimeError):
            resolved_parent = requested.parent
        for scope in self._scopes:
            stage_results = scope["stage_results"]
            if stage_results is None:
                continue
            stage_directory = _stage_directory(scope["paths"], stage_value)
            try:
                matches_scope = resolved_parent == stage_directory.resolve()
            except (OSError, RuntimeError):
                matches_scope = False
            if not matches_scope:
                continue
            loaded = stage_results.load(stage, path)
            return LoadedResultDto(
                result_id=_encode_stage_result_id(
                    loaded.reference.stage, loaded.measurement_id
                ),
                filename=loaded.path.name,
                result=loaded.result,
                run_id=loaded.result.run_id,
                sha256=loaded.sha256,
                size_bytes=loaded.size_bytes,
            )
        if self.stage_results is None:
            raise ValueError("阶段结果仓储未装配，无法按文件加载正式结果")
        # 没有匹配到任何 Mock/附加范围时交给主仓库给出既有目录边界错误。
        loaded = self.stage_results.load(stage, path)
        return LoadedResultDto(
            result_id=_encode_stage_result_id(
                loaded.reference.stage, loaded.measurement_id
            ),
            filename=loaded.path.name,
            result=loaded.result,
            run_id=loaded.result.run_id,
            sha256=loaded.sha256,
            size_bytes=loaded.size_bytes,
        )

    def stage_artifact_path(
        self,
        stage: MeasurementStage | str,
        measurement_id: str,
        kind: ArtifactKind | str,
    ) -> str | None:
        """按阶段与测量身份定位同目录交付产物；不存在时返回 ``None``。

        定位委托阶段产物仓库：文件名由正式身份与产物类型构造，目标必须展开符号
        链接后仍直接位于阶段目录内且是普通文件。未装配定位端口、参数非法或目录
        边界不成立时抛出 ``ValueError``（页面据此报告“不可用”），文件确实不存在
        时才返回 ``None``。
        """
        any_artifacts = False
        for scope in self._scopes:
            stage_artifacts = scope["stage_artifacts"]
            if stage_artifacts is None:
                continue
            any_artifacts = True
            try:
                target = stage_artifacts.locate(stage, measurement_id, kind)
            except ArtifactGenerationError as error:
                # 端口用产物异常表达“目录边界不成立”；查询边界统一成参数/路径错误，
                # 让上层按同一个可预期失败分支处理，而不是区分实现细节。
                raise ValueError(f"阶段产物定位参数非法: {error}") from error
            if target is not None:
                return str(target)
        if not any_artifacts:
            raise ValueError("未装配阶段产物定位，无法定位阶段结果产物")
        return None

    # -- 内部工具 -----------------------------------------------------------

    @staticmethod
    def _decode(result_id: str) -> tuple[str, str]:
        decoded = _decode_run_result_id(result_id)
        if decoded is None:
            raise ValueError(f"无效的结果标识: {result_id!r}")
        return decoded

    def _expected_measurement_type(
        self, run_id: str, relative_path: str
    ) -> MeasurementType | None:
        _history, expected = self._run_history_for_result(run_id, relative_path)
        return expected

    @staticmethod
    def _history_owns_run(history: Any, run_id: str) -> bool | None:
        """判断历史来源是否拥有该运行目录；无法判断时返回 ``None``。"""
        runs = getattr(history, "runs", None)
        root = getattr(runs, "root", None)
        if root is None:
            return None
        try:
            layout = runs.layout(run_id)
        except (OSError, ValueError, TypeError):
            return None
        directory = Path(layout.run_directory)
        try:
            if is_link_or_junction(directory):
                return True
            return directory.exists()
        except OSError:
            return None

    def _run_history_for_result(
        self, run_id: str, relative_path: str
    ) -> tuple[Any, MeasurementType | None]:
        for scope in self._scopes:
            history = scope["run_history"]
            owns = self._history_owns_run(history, run_id)
            if owns is False:
                continue
            try:
                entries = history.list_results(run_id)
            except (OSError, ValueError):
                if owns is True:
                    return history, None
                continue
            for entry in entries:
                if entry.result_id == relative_path:
                    return history, measurement_type_for_result_type(
                        entry.result_type
                    )
            if owns is True:
                return history, None
        return self._scopes[0]["run_history"], None

    def _scope_for_history(self, history: Any) -> Mapping[str, Any] | None:
        for scope in self._scopes:
            if scope["run_history"] is history:
                return scope
        return None

    def _load_verified(
        self,
        run_id: str,
        relative_path: str,
        expected: MeasurementType,
        *,
        history: Any | None = None,
    ) -> MeasurementResult:
        """读取已登记结果并解析为正式 DTO，同时校验与 manifest 登记类型一致。"""
        selected_history = history if history is not None else self.run_history
        document = selected_history.load(run_id, relative_path)
        scope = self._scope_for_history(selected_history)
        result = self._measurement_result(
            document,
            stage_results=(
                scope.get("stage_results") if scope is not None else self.stage_results
            ),
        )
        if result.measurement_type is not expected:
            raise ValueError(
                "结果文件类型与 manifest 登记不一致: "
                f"{relative_path} ({result.measurement_type.value} != {expected.value})"
            )
        return result

    def _measurement_result(
        self, document: Mapping[str, Any], *, stage_results: Any = None
    ) -> MeasurementResult:
        """把运行目录登记的结果文档解析为正式结果 DTO。

        运行目录里可能只是阶段结果引用（阶段正式结果）：此时按引用中的
        阶段、路径与校验值读取阶段目录里的权威结果，列表和导出因此看到同一份已校验
        的正式 DTO。引用不是正式结果文档时仍按原路径解析，保持旧运行目录的读取语义。
        """
        resolved = resolve_stage_result_reference(
            document,
            stage_results if stage_results is not None else self.stage_results,
        )
        if resolved is not None:
            return resolved.result
        return measurement_result_from_document(document)


class ResultExportAdapter:
    def __init__(self, query: ResultQueryAdapter, paths: PathService, *,
                 protected_roots: tuple[Path, ...] = (), formal_paths: PathService | None = None):
        self.query = query
        self.paths = _validated_scope_paths(paths)
        formal_paths = _validated_scope_paths(formal_paths or self.paths)
        archive_paths = (
            formal_paths,
            formal_paths.simulation_paths,
            formal_paths.simulation_resume_paths,
        )
        self._protected_roots = (
            formal_paths.simulation_root,
            formal_paths.simulation_runs_root,
            formal_paths.simulation_resume_root,
            formal_paths.simulation_resume_runs_root,
            *protected_roots,
            *(root for scope in archive_paths for root in (
                scope.test_results_dir, scope.cable_loss_results_dir,
                scope.driver_mapping_results_dir, scope.amplifier_results_dir,
            )),
        )

    def _export_destination(self, target: str) -> Path:
        requested = Path(target).absolute()
        destination = requested.resolve()
        for root in self._protected_roots:
            if requested.is_relative_to(root.absolute()) or destination.is_relative_to(root.resolve()):
                raise ValueError("不能另存到受保护的结果或运行归档目录，请选择其他位置")
        return destination

    def export_json(self, result_id: str, target: str) -> None:
        destination = self._export_destination(target)
        data = self.query.read_bytes(result_id)
        with open_binary_atomic(destination) as output:
            output.write(data)

    def export_csv(self, result_id: str, target: str) -> None:
        destination = self._export_destination(target)
        result = self.query.load(result_id).result
        with TemporaryDirectory() as staging:
            visualizer = DataVisualization(output_dir=Path(staging))
            generated = visualizer.generate_csv_report(result)
            if generated is None:
                raise ValueError("没有可导出的 CSV 数据")
            with generated.open("rb") as source, open_binary_atomic(destination) as output:
                shutil.copyfileobj(source, output)

    def export_report(self, result_id: str) -> str:
        """生成测试汇总报告（HTML + 图表），返回实际报告位置。

        报告内容只来自**归档结果**：配置快照、测量时间与来源文件名都按结果契约读取。
        适配器既不接收“当前配置”，也不写入生成时刻，因此历史结果的报告副本与自动归档
        写回运行目录的报告使用同一份结果事实，可以追溯到明确的 ``run_id`` 与结果标识。
        """
        loaded = self.query.load(result_id)
        report_result = build_report_result(
            loaded.result, original_filename=loaded.filename
        )
        report_path = DataVisualization(
            output_dir=self._report_output_dir()
        ).create_summary_report(report_result, loaded.filename)
        return str(report_path)

    def _report_output_dir(self) -> Path:
        return self.paths.test_results_dir / unique_directory_name("report")
