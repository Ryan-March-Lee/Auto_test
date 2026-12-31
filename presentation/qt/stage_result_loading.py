"""阶段结果文件的窗口侧加载：从"已拿到的路径"到阶段结果 DTO、页面回显与来源登记。

本模块只处理"已经选定路径之后"的事：按显式路径加载、校验文件摘要、把来源信息交回页面，
以及在仿真运行结束后按本次结果的权威文件回填下游校准来源。原生文件选择器（``QFileDialog``）
留在 :mod:`presentation.qt.stage_result_selection`（QWidget 宿主）：只有在调用方没有带路径、
确实需要弹出选择器时，本模块才在函数内惰性导入它。

独立 QML 路径总是带着 QML 选择器给出的路径调用（用户取消时是空串），因此不会触发该惰性
导入；惰性导入的调用条件登记在 ``tests/support/independent_path_probe.py`` 的
``LAZY_IMPORT_ROWS``（D7 收口）。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Callable

from application.ports.gui_data_service import LoadedResultDto
from application.dto.measurement_results import MeasurementStatus
from application.dto.measurement_requests import StageResultDigest
from application.ports.stage_result_repository import MeasurementStage
from infrastructure.logging.app_logging import get_logger

from .measurement_state import MeasurementKind, MeasurementResultReference
from .load_target_model import UNFINISHED_LOAD_KEY

logger = get_logger(__name__)


def load_selected_result(
    path: str,
    *,
    results: Any,
    stage: MeasurementStage | str,
    label: str,
    log: Callable[[str], Any],
) -> tuple[str, LoadedResultDto] | None:
    """按显式路径加载阶段结果；用户取消或加载失败时返回 ``None``。

    可预期的失败只有两类：用户取消（空路径），以及文件不可读/不是对应阶段的正式结果
    （``OSError``/``ValueError``）；两者都通过日志呈现，不吞掉其他程序错误。
    调用方在返回 ``None`` 时保持页面原样，不覆盖已有选择。
    """
    if not path:
        log(f"已取消选择{label}")
        return None
    try:
        loaded = results.load_stage_result(stage, path)
        # S4.3：显式阶段文件加载只接受 completed 正式结果；即使查询替身返回了部分/
        # 未完成 DTO 也拒绝回传给页面与校准链路，页面原选择保持不变。
        if getattr(loaded.result, "status", None) is not MeasurementStatus.COMPLETED:
            raise ValueError(
                f"{label}结果不是 completed 正式状态，不能作为正式结果或校准输入加载"
            )
    except (OSError, ValueError) as error:
        logger.warning("加载%s失败: %s", label, error)
        log(f"加载{label}失败: {error}")
        return None
    return path, loaded


def _measurement_session(window: Any) -> Any:
    """优先使用稳定门面；仅测试替身可回退到旧查询入口。"""
    coordinator = getattr(window, "coordinator", None)
    if coordinator is None:
        return window
    if hasattr(coordinator, "measurement_session"):
        return coordinator.measurement_session
    return coordinator


def _result_paths(window: Any) -> Any:
    """当前作用域的结果目录：仿真运行返回仿真路径，正式运行返回真实路径。"""
    session = _measurement_session(window)
    if hasattr(session, "current_result_paths"):
        return session.current_result_paths()
    return window.paths


def _result_query(window: Any) -> Any:
    """当前作用域的阶段结果查询；不按模式回退到全局真实结果查询。"""
    session = _measurement_session(window)
    if hasattr(session, "current_result_query"):
        return session.current_result_query()
    return window.gui_data_service.results


def _select_result(
    window: Any,
    *,
    results: Any,
    directory: Any,
    stage: MeasurementStage | str,
    title: str,
    label: str,
    log: Callable[[str], Any],
    selected_path: str | None = None,
) -> tuple[str, LoadedResultDto] | None:
    """拿路径：调用方给了路径就直接加载，没给才弹出原生选择器（惰性导入宿主）。"""
    if selected_path is None:
        from .stage_result_selection import choose_stage_result

        return choose_stage_result(
            window, results=results, directory=directory, stage=stage,
            title=title, label=label, log=log,
        )
    return load_selected_result(
        selected_path, results=results, stage=stage, label=label, log=log
    )


def _choose(
    window: Any,
    stage: MeasurementStage,
    *,
    title: str,
    label: str,
    directory: Any,
) -> tuple[str, LoadedResultDto] | None:
    """四个入口共用的"选文件并按显式路径加载"；取消或失败返回 ``None``。"""
    return _select_result(
        window, results=_result_query(window),
        directory=directory, stage=stage, title=title, label=label,
        log=window.add_log_message,
    )


def _missing_digest(loaded: Any) -> bool:
    """显式加载的阶段结果必须带文件事实摘要，缺失或非法时拒绝采用与显示。"""
    sha256 = getattr(loaded, "sha256", None)
    size_bytes = getattr(loaded, "size_bytes", None)
    return (
        not isinstance(sha256, str)
        or not sha256.strip()
        or isinstance(size_bytes, bool)
        or not isinstance(size_bytes, int)
        or size_bytes < 0
    )


def _choose_and_show(
    window: Any,
    stage: MeasurementStage,
    *,
    title: str,
    label: str,
    directory: Any,
    show: Callable[..., Any],
    consumer: str,
    selected_path: str | None = None,
) -> None:
    """选文件、按显式路径加载，再把来源信息与文件事实交回页面。

    页面保存路径、来源显示信息和选择时的摘要；取消或失败保持页面原样。缺少摘要说明
    查询实现没有返回可复核的文件事实，这份选择不能进入测量启动链路，因此按加载失败
    处理，而不是留下一个"看起来能开始"的空壳选择。
    """
    selected = _select_result(
        window, results=_result_query(window), directory=directory, stage=stage,
        title=title, label=label, log=window.add_log_message,
        selected_path=selected_path,
    )
    if selected is None:
        return
    path, loaded = selected
    if _missing_digest(loaded):
        logger.warning("阶段结果 %s 缺少文件摘要，不能作为测量输入", loaded.filename)
        window.add_log_message(f"加载{label}失败: 结果缺少文件摘要")
        return
    sha256 = loaded.sha256
    size_bytes = loaded.size_bytes
    try:
        _adopt_selected_result(
            window,
            stage,
            path,
            sha256=sha256,
            size_bytes=size_bytes,
            consumer=consumer,
        )
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        logger.warning("登记%s阶段导入失败: %s", label, error)
        window.add_log_message(f"导入{label}失败: {error}")
        return
    show(
        path=path,
        filename=loaded.filename,
        created_at=loaded.result.created_at,
        sha256=sha256,
        size_bytes=size_bytes,
    )


def _adopt_selected_result(
    window: Any,
    stage: MeasurementStage,
    path: str,
    *,
    sha256: str,
    size_bytes: int,
    consumer: str,
) -> None:
    """只有已提交的活动运行才把选择记为阶段完成；无运行时仍可只读选作输入。"""
    digest = StageResultDigest(sha256=sha256, size_bytes=size_bytes)
    if not hasattr(window, "coordinator"):
        return
    adopted = _measurement_session(window).adopt_external_stage_result(
        stage.value,
        path,
        digest=digest,
        consumer=consumer,
    )
    if adopted is None:
        return
    refresh = getattr(window, "refresh_run_stage_statuses", None)
    if not callable(refresh):
        refresh = getattr(getattr(window, "workspace", None), "refresh_run_stage_statuses", None)
    if callable(refresh):
        refresh()
    if adopted:
        log = getattr(window, "add_log_message", None)
        if callable(log):
            log(f"已将外部{stage.value}结果登记为当前运行的已完成阶段")


def load_cable_loss_result(window: Any, selected_path: str | None = None) -> None:
    """由用户显式选择线损页展示的结果文件；取消或失败都保留当前显示。"""
    selected = _select_result(
        window, results=_result_query(window),
        directory=_result_paths(window).cable_loss_results_dir,
        stage=MeasurementStage.CABLE_LOSS, title="选择线损测量结果",
        label="线损测量结果", log=window.add_log_message,
        selected_path=selected_path,
    )
    if selected is None:
        return
    path, loaded = selected
    if _missing_digest(loaded):
        logger.warning("线损测量结果 %s 缺少文件摘要，不能作为测量输入", loaded.filename)
        window.add_log_message("加载线损测量结果失败: 结果缺少文件摘要")
        return
    sha256 = loaded.sha256
    size_bytes = loaded.size_bytes
    try:
        _adopt_selected_result(
            window,
            MeasurementStage.CABLE_LOSS,
            path,
            sha256=sha256,
            size_bytes=size_bytes,
            consumer="cable_loss",
        )
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        logger.warning("登记线损阶段导入失败: %s", error)
        window.add_log_message(f"导入线损阶段失败: {error}")
        return
    window.cable_loss_page.show_loaded_result(
        MeasurementResultReference(
            result_id=loaded.result_id,
            kind=MeasurementKind.CABLE_LOSS,
            value=loaded.result,
            source="stage_result",
        ),
        filename=loaded.filename,
    )


def load_driver_mapping_cable_loss(window: Any, selected_path: str | None = None) -> None:
    """显式选择驱动映射使用的线损结果；页面回显来源文件与测量时间。"""
    _choose_and_show(
        window, MeasurementStage.CABLE_LOSS,
        title="选择驱动映射使用的线损测量结果",
        label="驱动映射使用的线损测量结果",
        directory=_result_paths(window).cable_loss_results_dir,
        show=window.driver_mapping_page.show_loaded_cable_loss,
        consumer="driver_mapping",
        selected_path=selected_path,
    )


def load_amplifier_cable_loss(window: Any, selected_path: str | None = None) -> None:
    """显式选择主功放使用的线损结果；页面回显来源文件与测量时间。"""
    _choose_and_show(
        window, MeasurementStage.CABLE_LOSS,
        title="选择主功放使用的线损测量结果",
        label="主功放使用的线损测量结果",
        directory=_result_paths(window).cable_loss_results_dir,
        show=window.amplifier_page.show_loaded_cable_loss,
        consumer="amplifier",
        selected_path=selected_path,
    )


def load_amplifier_driver_mapping(window: Any, selected_path: str | None = None) -> None:
    """显式选择主功放使用的驱动映射结果；与线损选择互不覆盖。"""
    _choose_and_show(
        window, MeasurementStage.DRIVER_MAPPING,
        title="选择主功放使用的驱动映射结果",
        label="主功放使用的驱动映射结果",
        directory=_result_paths(window).driver_mapping_results_dir,
        show=window.amplifier_page.show_loaded_driver_mapping,
        consumer="amplifier",
        selected_path=selected_path,
    )


def _load_full_stage_result(
    window: Any,
    stage: MeasurementStage,
    *,
    kind: MeasurementKind,
    title: str,
    label: str,
    page_attribute: str,
    directory_name: str,
    consumer: str,
    selected_path: str | None = None,
) -> None:
    """显式选择本阶段的完整正式结果并显示；只校验并采用，不改校准输入。"""
    selected = _select_result(
        window,
        results=_result_query(window),
        directory=getattr(_result_paths(window), directory_name),
        stage=stage,
        title=title,
        label=label,
        log=window.add_log_message,
        selected_path=selected_path,
    )
    if selected is None:
        return
    path, loaded = selected
    if _missing_digest(loaded):
        window.add_log_message(f"加载{label}失败: 结果缺少文件摘要")
        return
    try:
        _adopt_selected_result(
            window,
            stage,
            path,
            sha256=loaded.sha256,
            size_bytes=loaded.size_bytes,
            consumer=consumer,
        )
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        logger.warning("登记%s阶段导入失败: %s", label, error)
        window.add_log_message(f"导入{label}失败: {error}")
        return
    page = getattr(window, page_attribute)
    page.show_loaded_result(
        MeasurementResultReference(
            result_id=loaded.result_id,
            kind=kind,
            value=loaded.result,
            source="stage_result",
        ),
        filename=loaded.filename,
    )


def load_driver_mapping_result(window: Any, selected_path: str | None = None) -> None:
    """显式选择驱动映射页展示的完整结果。"""
    _load_full_stage_result(
        window,
        MeasurementStage.DRIVER_MAPPING,
        kind=MeasurementKind.DRIVER_MAPPING,
        title="选择驱动映射测量结果",
        label="驱动映射测量结果",
        page_attribute="driver_mapping_page",
        directory_name="driver_mapping_results_dir",
        consumer="driver_mapping",
        selected_path=selected_path,
    )


def load_amplifier_result(window: Any, selected_path: str | None = None) -> None:
    """显式选择主功放页展示的完整结果。"""
    _load_full_stage_result(
        window,
        MeasurementStage.AMPLIFIER,
        kind=MeasurementKind.AMPLIFIER,
        title="选择主功放测量结果",
        label="主功放测量结果",
        page_attribute="amplifier_page",
        directory_name="amplifier_results_dir",
        consumer="amplifier",
        selected_path=selected_path,
    )


#: 阶段完成后需要回填的下游页面：``(页面标签, 页面属性, 回填方法, 选择属性)``。
#: 线损结果同时是驱动映射与主功放的上游校准输入；驱动映射结果只回填主功放。
_SIMULATION_BACKFILL_TARGETS = {
    MeasurementKind.CABLE_LOSS: (
        (
            "驱动映射使用的线损结果",
            "driver_mapping_page",
            "show_loaded_cable_loss",
            "cable_loss_selection",
        ),
        (
            "主功放使用的线损结果",
            "amplifier_page",
            "show_loaded_cable_loss",
            "cable_loss_selection",
        ),
    ),
    MeasurementKind.DRIVER_MAPPING: (
        (
            "主功放使用的驱动映射结果",
            "amplifier_page",
            "show_loaded_driver_mapping",
            "driver_mapping_selection",
        ),
    ),
}

_STAGE_FOR_KIND = {
    MeasurementKind.CABLE_LOSS: MeasurementStage.CABLE_LOSS,
    MeasurementKind.DRIVER_MAPPING: MeasurementStage.DRIVER_MAPPING,
}


def backfill_simulated_calibration(window: Any, reference: Any) -> None:
    """仿真运行阶段完成后，用仿真作用域结果查询按显式路径回填下游校准来源。

    只在仿真运行内生效：正式运行的校准输入仍由用户显式选择，页面不会因为一次测量
    完成就悄悄换掉输入。路径取本次结果自带的 ``archive_path``（阶段结果权威文件），
    不扫描目录、不猜最新文件；文件内容、阶段边界与摘要仍由结果查询实现校验。

    用户手动选择的另一份结果不会被覆盖：只有当前选择为空、或正好指向本次刚完成的
    同一份文件时才替换；保留时在日志中说明原因。回填失败只记录日志，不阻断已经完成
    的测量，也不改写页面的现有选择。
    """
    if not hasattr(window, "coordinator"):
        return
    if not _measurement_session(window).is_simulated_run_active():
        return
    kind = getattr(reference, "kind", None)
    targets = _SIMULATION_BACKFILL_TARGETS.get(kind)
    if not targets:
        return
    value = getattr(reference, "value", None)
    result_reference = getattr(value, "result_reference", None)
    if not isinstance(result_reference, Mapping):
        window.add_log_message("仿真结果缺少结果引用，无法自动回填校准来源")
        return
    path = result_reference.get("archive_path")
    if not isinstance(path, str) or not path.strip():
        window.add_log_message("仿真结果缺少阶段结果路径，无法自动回填校准来源")
        return
    path = path.strip()
    stage = _STAGE_FOR_KIND[kind]
    query = _result_query(window)
    for label, page_attribute, shower_name, selection_attribute in targets:
        page = getattr(window, page_attribute, None)
        if page is None:
            continue
        selection = getattr(page, selection_attribute, None)
        selected_path = getattr(selection, "path", None)
        if selection is not None and selected_path != path:
            window.add_log_message(
                f"{label}保留当前手动选择；本次完成的仿真结果未自动回填"
            )
            continue
        try:
            loaded = query.load_stage_result(stage, path)
            sha256 = getattr(loaded, "sha256", None)
            size_bytes = getattr(loaded, "size_bytes", None)
            if sha256 is None or size_bytes is None:
                raise ValueError("结果缺少文件摘要")
            getattr(page, shower_name)(
                path=path,
                filename=loaded.filename,
                created_at=loaded.result.created_at,
                sha256=sha256,
                size_bytes=size_bytes,
            )
        except (OSError, ValueError) as error:
            logger.warning("仿真校准来源自动回填失败: %s", error)
            window.add_log_message(
                f"{label}自动回填失败（可手动选择）: {error}"
            )
            continue
        window.add_log_message(
            f"{label}已按本次仿真结果自动回填：{loaded.filename}"
        )


# ---------------------------------------------------------------------------
# 「未完成测量」分类入口辅助（只读 S1.4c 发现端口，不进入校准选择或正式结果登记）
# ---------------------------------------------------------------------------


def is_unfinished_load_key(key: Any) -> bool:
    """判断加载来源键是否属于「未完成测量」分类（独立于校准键与正式结果键）。"""
    return key == UNFINISHED_LOAD_KEY


def list_unfinished_resume_tasks(discovery: Any) -> tuple[Any, ...]:
    """通过 S1.4c ``ResumeDiscoveryPort.list_incomplete_tasks`` 只读列举未完成摘要。

    不取会话锁、不写库/WAL、不调用 ``load_task``、不触发任何仪器动作。
    """
    if discovery is None or not callable(getattr(discovery, "list_incomplete_tasks", None)):
        return ()
    return tuple(discovery.list_incomplete_tasks())


def load_unfinished_resume_task(
    discovery: Any,
    stage_task_id: str,
    *,
    view_model: Any = None,
) -> Any:
    """只读加载目标 ``stage_task_id`` 明细（绝不调用 ``adopt_external_stage_result``）。

    提供 ``view_model``（``ResumeManagementViewModel``）时走其只读加载与投影逻辑；
    否则直接返回 ``ResumeDiscoveryPort.load_task`` 的只读明细。
    """
    if view_model is not None and callable(getattr(view_model, "load_task", None)):
        return view_model.load_task(stage_task_id)
    if discovery is None or not callable(getattr(discovery, "load_task", None)):
        raise ValueError("未提供有效的 ResumeDiscoveryPort 只读发现端口")
    return discovery.load_task(stage_task_id)


__all__ = [
    "backfill_simulated_calibration",
    "is_unfinished_load_key",
    "list_unfinished_resume_tasks",
    "load_amplifier_cable_loss",
    "load_amplifier_driver_mapping",
    "load_amplifier_result",
    "load_cable_loss_result",
    "load_driver_mapping_cable_loss",
    "load_driver_mapping_result",
    "load_selected_result",
    "load_unfinished_resume_task",
]
