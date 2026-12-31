"""项目文件系统路径服务及兼容路径导出。"""

import os
import stat
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Union
from uuid import uuid4

from application.errors import ConfigurationError


PathLike = Union[str, Path]


class PathScope(str, Enum):
    """路径服务作用域：显式区分正规数据根与两类 Mock 作用域。"""

    DATA_ROOT = "data_root"
    SIMULATION = "simulation"
    SIMULATION_RESUME = "simulation_resume"


def same_absolute_path(first: PathLike, second: PathLike) -> bool:
    """按平台大小写规则比较两个路径的规范化绝对路径（不跟随链接）。"""
    first_text = os.path.normcase(os.path.abspath(os.fspath(first)))
    second_text = os.path.normcase(os.path.abspath(os.fspath(second)))
    return first_text == second_text


def is_link_or_junction(path: PathLike) -> bool:
    """判断路径本身是否为符号链接或 Windows 目录联接（不跟随链接）。"""
    candidate = Path(path)
    try:
        if candidate.is_symlink():
            return True
    except OSError:
        return True
    try:
        info = os.lstat(candidate)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if attributes & reparse_flag:
        return True
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError):
        return True
    return not same_absolute_path(candidate, resolved)


def _require_no_link_components(
    target: Path, *, base: Path, description: str
) -> None:
    """要求 ``base`` 到 ``target`` 的每一级已存在路径都不是链接/联接。"""
    try:
        relative = Path(target).relative_to(Path(base))
    except ValueError as error:
        raise ConfigurationError(
            f"{description}必须位于受控数据根内: {target}"
        ) from error
    current = Path(base)
    for part in relative.parts:
        current = current / part
        if not os.path.lexists(current):
            break
        if is_link_or_junction(current):
            raise ConfigurationError(
                f"{description}不能经过符号链接或目录联接: {current}"
            )


def _resolved_normcase(path: PathLike) -> str:
    return os.path.normcase(os.path.abspath(str(Path(path).resolve())))


def _paths_overlap(first: PathLike, second: PathLike) -> bool:
    """解析后的两个路径是否相等或互相包含。"""
    first_text = _resolved_normcase(first)
    second_text = _resolved_normcase(second)
    if first_text == second_text:
        return True
    first_prefix = first_text.rstrip(os.sep) + os.sep
    second_prefix = second_text.rstrip(os.sep) + os.sep
    return first_text.startswith(second_prefix) or second_text.startswith(first_prefix)


@dataclass(frozen=True)
class PathService:
    """从一个数据根目录派生应用所需的全部文件系统路径。

    服务不创建目录，也不读取环境变量，因此可以安全地在测试中注入临时根目录。
    默认构造总是正规数据根；Mock 作用域必须通过 ``simulation_paths`` /
    ``simulation_resume_paths`` 显式派生并携带父数据根，不能按目录名猜测。
    """

    root: Path
    _scope: PathScope = field(default=PathScope.DATA_ROOT, repr=False)
    _data_root: Optional[Path] = field(default=None, repr=False)

    def __post_init__(self) -> None:
        resolved_root = Path(self.root).expanduser().resolve()
        scope = PathScope(self._scope)
        if scope is PathScope.DATA_ROOT:
            if self._data_root is not None:
                raise ValueError("正规数据根不能携带作用域数据根")
            data_root = resolved_root
        else:
            if self._data_root is None:
                raise ValueError("Mock 作用域路径必须显式携带父数据根")
            data_root = Path(self._data_root).expanduser().resolve()
        object.__setattr__(self, "root", resolved_root)
        object.__setattr__(self, "_scope", scope)
        object.__setattr__(self, "_data_root", data_root)

    @property
    def scope(self) -> PathScope:
        return self._scope

    @property
    def data_root(self) -> Path:
        return self._data_root if self._data_root is not None else self.root

    @property
    def project_root(self) -> Path:
        return self.root

    @property
    def test_results_dir(self) -> Path:
        return self.root / "test_results"

    @property
    def configuration_snapshots_dir(self) -> Path:
        """用户可复用配置快照的独立目录。"""
        return self.test_results_dir / "configurations"

    @property
    def cable_loss_results_dir(self) -> Path:
        """线损正式结果的阶段目录。"""
        return self.test_results_dir / "cable_loss"

    @property
    def driver_mapping_results_dir(self) -> Path:
        """驱动映射正式结果的阶段目录。"""
        return self.test_results_dir / "driver_mapping"

    @property
    def amplifier_results_dir(self) -> Path:
        """主功放正式结果的阶段目录。"""
        return self.test_results_dir / "amplifier"

    @property
    def config_file(self) -> Path:
        return self.root / "config.json"

    @property
    def instruments_file(self) -> Path:
        """设备表（仪器注册表）文件。"""
        return self.root / "instruments.json"

    @property
    def cable_loss_file(self) -> Path:
        return self.test_results_dir / "cable_loss_results.json"

    @property
    def assets_dir(self) -> Path:
        return self.root / "assets"

    @property
    def icons_dir(self) -> Path:
        return self.assets_dir / "icons"

    @property
    def images_dir(self) -> Path:
        return self.assets_dir / "images"

    @property
    def temp_dir(self) -> Path:
        return self.root / "temp"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def simulation_root(self) -> Path:
        """仿真运行的数据根：与真实 ``runs/``、``test_results/`` 完全隔离。

        派生关系固定为 ``temp/simulation_runs``；整目录可删，运行与结果都在其下，
        因此仿真运行既不会读真实结果，也不会污染正式结果。旧临时作用域返回自身；
        正规数据根即使恰好名为 ``simulation_resume`` 也不会被改写成别的根。
        """
        if self._scope is PathScope.SIMULATION:
            return self.root
        return self.data_root / "temp" / SIMULATION_ROOT_DIRNAME

    @property
    def simulation_runs_root(self) -> Path:
        """仿真运行目录根。

        必须显式传给 ``RunRepository(root=...)``；传 ``paths=`` 会让 ``runs/`` 落到
        ``test_results/runs``，与 4.2 的目录布局不一致。
        """
        return self.simulation_root / SIMULATION_RUNS_DIRNAME

    @property
    def simulation_configs_dir(self) -> Path:
        """仿真输入草稿目录（规范化后的编辑文档，唯一名原子写入）。"""
        return self.simulation_root / SIMULATION_CONFIGS_DIRNAME

    @property
    def simulation_paths(self) -> "PathService":
        """仿真作用域的路径服务：``test_results/<stage>`` 等全部从仿真根派生。"""
        if self._scope is PathScope.SIMULATION:
            return self
        return PathService(
            root=self.simulation_root,
            _scope=PathScope.SIMULATION,
            _data_root=self.data_root,
        )

    @property
    def simulation_resume_root(self) -> Path:
        """可续测 Mock 运行的持久数据根：与 ``temp/simulation_runs`` 分离。

        Mock 线损断点所在运行容器、冻结读数快照、阶段结果与正式结果都保存在
        ``<数据根>/simulation_resume/`` 下；旧临时目录清理不影响该根。持久作用域
        返回自身；正规数据根即使恰好名为 ``simulation_resume`` 仍在其下派生。
        """
        if self._scope is PathScope.SIMULATION_RESUME:
            return self.root
        return self.data_root / SIMULATION_RESUME_ROOT_DIRNAME

    @property
    def simulation_resume_runs_root(self) -> Path:
        """可续测 Mock 运行目录根：``<数据根>/simulation_resume/runs``。"""
        return self.simulation_resume_root / SIMULATION_RUNS_DIRNAME

    @property
    def simulation_resume_configs_dir(self) -> Path:
        """可续测 Mock 输入草稿目录：``<数据根>/simulation_resume/configs``。"""
        return self.simulation_resume_root / SIMULATION_CONFIGS_DIRNAME

    @property
    def simulation_resume_paths(self) -> "PathService":
        """可续测 Mock 作用域的路径服务（阶段结果等从持久根派生）。"""
        if self._scope is PathScope.SIMULATION_RESUME:
            return self
        return PathService(
            root=self.simulation_resume_root,
            _scope=PathScope.SIMULATION_RESUME,
            _data_root=self.data_root,
        )

    def require_isolated_simulation_resume(self) -> "PathService":
        """校验并返回持久 Mock 作用域；任何链接/联接或物理重叠均失败关闭。"""
        scope = (
            self
            if self._scope is PathScope.SIMULATION_RESUME
            else self.simulation_resume_paths
        )
        data_root = scope.data_root
        resume_root = data_root / SIMULATION_RESUME_ROOT_DIRNAME
        legacy_root = data_root / "temp" / SIMULATION_ROOT_DIRNAME
        formal_results = data_root / "test_results"
        formal_runs = data_root / "runs"
        _require_no_link_components(
            resume_root, base=data_root, description="Mock 持久数据根"
        )
        for relative in (
            ("configs",),
            ("runs",),
            ("test_results",),
            ("test_results", "cable_loss"),
            ("test_results", "driver_mapping"),
            ("test_results", "amplifier"),
        ):
            _require_no_link_components(
                resume_root.joinpath(*relative),
                base=data_root,
                description=f"Mock 持久路径 {'/'.join(relative)}",
            )
        if not same_absolute_path(scope.root, resume_root):
            raise ConfigurationError(
                f"Mock 持久作用域与受控数据根不一致: {scope.root}"
            )
        roots = (
            ("Mock 持久根", resume_root),
            ("旧 Mock 临时根", legacy_root),
            ("正式结果根", formal_results),
            ("正式运行根", formal_runs),
        )
        for index, (first_name, first) in enumerate(roots):
            for second_name, second in roots[index + 1:]:
                if _paths_overlap(first, second):
                    raise ConfigurationError(
                        f"{first_name}与{second_name}物理路径重叠或互为别名: "
                        f"{first} -> {second}"
                    )
        return scope

    def require_isolated_simulation_legacy(self) -> "PathService":
        """校验并返回旧 Mock 只读兼容作用域；不要求旧完整结果具有新标记。"""
        scope = (
            self
            if self._scope is PathScope.SIMULATION
            else self.simulation_paths
        )
        data_root = scope.data_root
        legacy_root = data_root / "temp" / SIMULATION_ROOT_DIRNAME
        resume_root = data_root / SIMULATION_RESUME_ROOT_DIRNAME
        formal_results = data_root / "test_results"
        formal_runs = data_root / "runs"
        _require_no_link_components(
            legacy_root, base=data_root, description="旧 Mock 临时根"
        )
        for relative in (
            ("runs",),
            ("test_results",),
            ("test_results", "cable_loss"),
            ("test_results", "driver_mapping"),
            ("test_results", "amplifier"),
        ):
            _require_no_link_components(
                legacy_root.joinpath(*relative),
                base=data_root,
                description=f"旧 Mock 临时路径 {'/'.join(relative)}",
            )
        if not same_absolute_path(scope.root, legacy_root):
            raise ConfigurationError(
                f"旧 Mock 作用域与受控数据根不一致: {scope.root}"
            )
        roots = (
            ("旧 Mock 临时根", legacy_root),
            ("Mock 持久根", resume_root),
            ("正式结果根", formal_results),
            ("正式运行根", formal_runs),
        )
        for index, (first_name, first) in enumerate(roots):
            for second_name, second in roots[index + 1:]:
                if _paths_overlap(first, second):
                    raise ConfigurationError(
                        f"{first_name}与{second_name}物理路径重叠或互为别名: "
                        f"{first} -> {second}"
                    )
        return scope

    def require_controlled_simulation_resume_runs_root(
        self, candidate: PathLike
    ) -> "PathService":
        """校验候选运行根就是显式持久作用域的运行根，返回持久作用域。"""
        scope = self.require_isolated_simulation_resume()
        expected = scope.simulation_resume_runs_root
        if not same_absolute_path(candidate, expected):
            raise ConfigurationError(
                f"Mock 续测运行仓储根不在受控持久根: {candidate}"
            )
        return scope


MOCK_DATA_DIRNAME = "mock_data"
MOCK_CONFIG_FILENAME = "config.mock.json"
MOCK_SCENARIO_FILENAME = "scenario.json"
#: 由 ``tools/build_simulation_readings.py`` 生成的原始读数包；与场景/正式结果同目录。
MOCK_READINGS_FILENAME = "readings.json"

# 仿真运行的数据根：``temp/simulation_runs/`` 下再分出 configs/、runs/ 与 test_results/。
# 真实 ``runs/`` 与 ``test_results/`` 从不参与，仿真结果也不会进入全局历史/可视化。
SIMULATION_ROOT_DIRNAME = "simulation_runs"
SIMULATION_RUNS_DIRNAME = "runs"
SIMULATION_CONFIGS_DIRNAME = "configs"
#: 可续测 Mock 专用持久根：位于同一数据根下，不属于可整目录清理的 temp/。
SIMULATION_RESUME_ROOT_DIRNAME = "simulation_resume"


class MockDataPathError(ConfigurationError):
    """Mock 数据路径契约失败：未知阶段、非法文件名或文件缺失。

    归入配置类异常（同时保留 :class:`ValueError` 基类），与
    :class:`application.dto.mock_scenario.MockScenarioError` 使用同一错误类别。
    """


class MockStage(str, Enum):
    """``mock_data`` 下拥有独立场景目录的测量阶段。

    ``value`` 就是场景目录名；与正式测量类型的对应关系记录在
    :data:`MOCK_STAGE_INDEX`。例如 ``driver_mapping`` 目录对应正式类型
    ``driver_power_mapping``，两者不能混用。
    """

    CABLE_LOSS = "cable_loss"
    DRIVER_MAPPING = "driver_mapping"
    AMPLIFIER = "amplifier"


@dataclass(frozen=True)
class MockStageEntry:
    """Mock 阶段索引中的一条只读事实。

    ``calibration_inputs`` 是启动该阶段前必须已存在的 Mock 阶段结果，按依赖顺序
    排列；线损没有校准输入，驱动映射依赖线损，主功放依赖线损和驱动映射。传入的
    任何序列都在构造时规范化为不可变 ``tuple``，索引建立后不能再被调用方改写。
    """

    stage: MockStage
    measurement_type: str
    calibration_inputs: tuple[MockStage, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.stage, MockStage):
            raise MockDataPathError(
                f"Mock 阶段必须是 MockStage，收到 {type(self.stage).__name__}"
            )
        if not isinstance(self.measurement_type, str):
            raise MockDataPathError("Mock 阶段的测量类型必须是字符串")
        if not self.measurement_type.strip():
            raise MockDataPathError("Mock 阶段的测量类型不能为空")
        if self.measurement_type != self.measurement_type.strip():
            raise MockDataPathError("Mock 阶段的测量类型不能包含首尾空白")
        inputs = self.calibration_inputs
        if isinstance(inputs, (str, bytes)):
            raise MockDataPathError(
                "Mock 校准输入阶段不能是字符串，必须是 MockStage 序列"
            )
        try:
            normalized_inputs = tuple(inputs)
        except TypeError as error:
            raise MockDataPathError(
                "Mock 校准输入阶段必须是 MockStage 序列，"
                f"收到 {type(inputs).__name__}"
            ) from error
        seen: set[MockStage] = set()
        for dependency in normalized_inputs:
            if not isinstance(dependency, MockStage):
                raise MockDataPathError(
                    "Mock 校准输入阶段必须是 MockStage，"
                    f"收到 {type(dependency).__name__}"
                )
            if dependency is self.stage:
                raise MockDataPathError(
                    f"Mock 阶段 {self.stage.value} 不能依赖自身的校准结果"
                )
            if dependency in seen:
                raise MockDataPathError(
                    f"Mock 阶段 {self.stage.value} 的校准输入阶段重复: "
                    f"{dependency.value}"
                )
            seen.add(dependency)
        object.__setattr__(self, "calibration_inputs", normalized_inputs)


MOCK_STAGE_INDEX: Mapping[MockStage, MockStageEntry] = MappingProxyType(
    {
        MockStage.CABLE_LOSS: MockStageEntry(
            stage=MockStage.CABLE_LOSS,
            measurement_type="cable_loss",
        ),
        MockStage.DRIVER_MAPPING: MockStageEntry(
            stage=MockStage.DRIVER_MAPPING,
            measurement_type="driver_power_mapping",
            calibration_inputs=(MockStage.CABLE_LOSS,),
        ),
        MockStage.AMPLIFIER: MockStageEntry(
            stage=MockStage.AMPLIFIER,
            measurement_type="amplifier",
            calibration_inputs=(MockStage.CABLE_LOSS, MockStage.DRIVER_MAPPING),
        ),
    }
)


def _available_mock_stages() -> str:
    return "、".join(stage.value for stage in MockStage)


def coerce_mock_stage(value: Union[MockStage, str]) -> MockStage:
    """把阶段目录名或枚举值统一为 :class:`MockStage`，未知值给出可读错误。"""
    if isinstance(value, MockStage):
        return value
    if not isinstance(value, str):
        raise MockDataPathError(
            "Mock 阶段必须是字符串或 MockStage，"
            f"收到 {type(value).__name__}；可用阶段: {_available_mock_stages()}"
        )
    normalized = value.strip()
    if not normalized:
        raise MockDataPathError(
            f"Mock 阶段不能为空；可用阶段: {_available_mock_stages()}"
        )
    try:
        return MockStage(normalized)
    except ValueError as error:
        raise MockDataPathError(
            f"未知的 Mock 阶段: {value!r}；可用阶段: {_available_mock_stages()}"
        ) from error


def mock_stage_entry(stage: Union[MockStage, str]) -> MockStageEntry:
    """返回阶段索引条目；未知阶段抛 :class:`MockDataPathError`。"""
    return MOCK_STAGE_INDEX[coerce_mock_stage(stage)]


def mock_measurement_type_for_stage(stage: Union[MockStage, str]) -> str:
    """返回 Mock 阶段对应的正式测量类型。

    返回值与 :class:`application.dto.measurement_results.MeasurementType` 的取值
    一一对应。路径模块只保存字符串，以免基础设施反向依赖应用层；转换成正式枚举
    由场景契约负责，取值漂移由跨层一致性用例发现。
    """
    return mock_stage_entry(stage).measurement_type


def mock_stage_for_measurement_type(measurement_type: str) -> MockStage:
    """按正式测量类型查找 Mock 阶段，未知类型抛 :class:`MockDataPathError`。"""
    if not isinstance(measurement_type, str):
        raise MockDataPathError(
            "测量类型必须是字符串，"
            f"收到 {type(measurement_type).__name__}"
        )
    normalized = measurement_type.strip()
    for stage, entry in MOCK_STAGE_INDEX.items():
        if entry.measurement_type == normalized:
            return stage
    available = "、".join(
        entry.measurement_type for entry in MOCK_STAGE_INDEX.values()
    )
    raise MockDataPathError(
        f"未知的 Mock 测量类型: {measurement_type!r}；可用类型: {available}"
    )


# Windows 保留设备名：即使带扩展名也会被系统解析成设备，不能作为 Mock 结果文件名。
_RESERVED_WINDOWS_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def _require_plain_file_name(filename: str, *, stage: MockStage) -> str:
    """校验结果文件名是阶段目录内的纯文件名，不允许路径分隔或盘符。"""
    if not isinstance(filename, str):
        raise MockDataPathError(
            f"Mock {stage.value} 结果文件名必须是字符串，"
            f"收到 {type(filename).__name__}"
        )
    if not filename:
        raise MockDataPathError(f"Mock {stage.value} 结果文件名不能为空")
    if filename != filename.strip():
        raise MockDataPathError(
            f"Mock {stage.value} 结果文件名不能包含首尾空白: {filename!r}"
        )
    if filename in (".", ".."):
        raise MockDataPathError(
            f"Mock {stage.value} 结果文件名不能是相对目录标记: {filename!r}"
        )
    for separator in ("/", "\\", ":", "\0"):
        if separator in filename:
            raise MockDataPathError(
                f"Mock {stage.value} 结果文件名必须是阶段目录内的纯文件名: "
                f"{filename!r}"
            )
    if filename.endswith("."):
        raise MockDataPathError(
            f"Mock {stage.value} 结果文件名不能以点结尾: {filename!r}"
        )
    if filename.split(".", 1)[0].upper() in _RESERVED_WINDOWS_NAMES:
        raise MockDataPathError(
            f"Mock {stage.value} 结果文件名不能是 Windows 保留设备名: {filename!r}"
        )
    return filename


def _is_within(path: Path, directory: Path) -> bool:
    """``path`` 是否位于 ``directory`` 之内；两者都应已解析为绝对路径。"""
    try:
        path.relative_to(directory)
    except ValueError:
        return False
    return True


def _resolve_mock_path(path: Path, *, description: str) -> Path:
    """解析绝对路径；链接成环或目标不可达时以 :class:`MockDataPathError` 失败。"""
    try:
        return path.resolve()
    except (OSError, RuntimeError) as error:
        raise MockDataPathError(f"{description}无法解析: {path}") from error


def _require_file_in_stage(
    candidate: Path,
    *,
    stage: MockStage,
    stage_directory: Path,
    mock_data_directory: Path,
    project_root: Path,
    description: str,
) -> Path:
    """确认候选路径解析后仍是阶段目录内的普通文件，返回解析后的绝对路径。

    校验顺序固定为“数据目录在项目根目录内 → 阶段目录在数据目录内 → 文件是阶段
    目录的直接子项”，因此符号链接、Windows 目录联接（junction）或指向上级目录的
    路径都会在读取前失败，不会把 Mock 数据解析到 ``mock_data`` 或项目之外。返回
    解析后的路径，调用方拿到的是随后真正会被读取的那个文件。
    """
    mock_root = _resolve_mock_path(mock_data_directory, description="Mock 数据目录")
    if not _is_within(mock_root, project_root):
        raise MockDataPathError(
            f"Mock 数据目录不能指向项目根目录之外: {mock_data_directory}"
        )
    stage_root = _resolve_mock_path(stage_directory, description="Mock 阶段目录")
    if not _is_within(stage_root, mock_root):
        raise MockDataPathError(
            f"Mock {stage.value} 阶段目录不能指向 mock_data 之外: {stage_directory}"
        )
    resolved = _resolve_mock_path(candidate, description=description)
    if resolved.parent != stage_root:
        raise MockDataPathError(
            f"{description}必须直接位于 {stage.value} 阶段目录: {candidate}"
        )
    try:
        is_file = resolved.is_file()
    except OSError as error:
        raise MockDataPathError(f"{description}无法访问: {resolved}") from error
    if not is_file:
        raise MockDataPathError(f"{description}不存在或不是普通文件: {resolved}")
    return resolved


@dataclass(frozen=True)
class MockDataPathService:
    """从项目根目录派生只读的 Mock 场景与正式结果路径。

    服务不创建目录、不读取场景内容，也不改变正式 :class:`PathService` 的结果目录。
    场景或结果缺失由 :meth:`require_scenario_path` / :meth:`require_result_path`
    以 :class:`MockDataPathError` 报告，方便仿真运行在进入前失败。

    两个 ``require_*`` 入口都在读取前解析链接，并确认 ``mock_data`` 仍在项目根目录
    内、阶段目录仍在 ``mock_data`` 内、目标仍是阶段目录的直接子文件；返回的是解析
    后的绝对路径。
    """

    root: Path

    def __post_init__(self) -> None:
        object.__setattr__(self, "root", Path(self.root).expanduser().resolve())

    @property
    def project_root(self) -> Path:
        return self.root

    @property
    def mock_data_dir(self) -> Path:
        """Mock 数据的只读根目录。"""
        return self.root / MOCK_DATA_DIRNAME

    @property
    def config_file(self) -> Path:
        """Mock 配置文档；固定对应仓库根目录的 ``config.mock.json``。"""
        return self.root / MOCK_CONFIG_FILENAME

    def stage_dir(self, stage: Union[MockStage, str]) -> Path:
        """返回某阶段的 Mock 数据目录，不检查目录是否存在。"""
        return self.mock_data_dir / coerce_mock_stage(stage).value

    def scenario_path(self, stage: Union[MockStage, str]) -> Path:
        """返回 ``mock_data/<stage>/scenario.json``，不检查文件是否存在。"""
        return self.stage_dir(stage) / MOCK_SCENARIO_FILENAME

    def readings_path(self, stage: Union[MockStage, str]) -> Path:
        """返回 ``mock_data/<stage>/readings.json``，不检查文件是否存在。"""
        return self.stage_dir(stage) / MOCK_READINGS_FILENAME

    def result_path(
        self, stage: Union[MockStage, str], filename: str
    ) -> Path:
        """返回阶段目录下的正式结果路径，拒绝任何越界文件名。

        文件名来自场景的 ``completion[].file``，只能是纯文件名；传入路径、盘符、
        相对目录标记、Windows 保留设备名或以点结尾的名字都会在拼接前失败，不会把
        结果解析到 ``mock_data/<stage>`` 之外。
        """
        target_stage = coerce_mock_stage(stage)
        directory = self.stage_dir(target_stage)
        return directory / _require_plain_file_name(filename, stage=target_stage)

    def calibration_input_stages(
        self, stage: Union[MockStage, str]
    ) -> tuple[MockStage, ...]:
        """返回启动该阶段前必须已存在的 Mock 校准结果阶段（按依赖顺序）。"""
        return mock_stage_entry(stage).calibration_inputs

    def require_scenario_path(self, stage: Union[MockStage, str]) -> Path:
        """返回已存在的场景文件；越界或缺失时以 :class:`MockDataPathError` 失败。"""
        target_stage = coerce_mock_stage(stage)
        return self._require_stage_file(
            target_stage,
            MOCK_SCENARIO_FILENAME,
            description=f"Mock {target_stage.value} 场景文件",
        )

    def require_scenario_path_for(self, measurement_type: str) -> Path:
        """按正式测量类型返回已存在的场景文件。

        仿真运行只持有测量类型（例如 ``driver_power_mapping``），目录名
        （``driver_mapping``）与枚举的对应关系仍只在本模块维护；调用方不需要再
        自己拼接 ``mock_data`` 路径。
        """
        stage = mock_stage_for_measurement_type(measurement_type)
        return self.require_scenario_path(stage)

    def require_result_path(
        self, stage: Union[MockStage, str], filename: str
    ) -> Path:
        """返回已存在的正式结果文件；越界或缺失时以可读错误失败。"""
        target_stage = coerce_mock_stage(stage)
        return self._require_stage_file(
            target_stage,
            _require_plain_file_name(filename, stage=target_stage),
            description=f"Mock {target_stage.value} 正式结果文件",
        )

    def require_readings_path(self, stage: Union[MockStage, str]) -> Path:
        """返回已存在的原始读数文件；越界或缺失时以可读错误失败。"""
        target_stage = coerce_mock_stage(stage)
        return self._require_stage_file(
            target_stage,
            MOCK_READINGS_FILENAME,
            description=f"Mock {target_stage.value} 原始读数文件",
        )

    def require_reference_path(self, reference: str) -> Path:
        """解析场景里的 ``mock_data/<stage>/<文件名>`` 校准引用并确认文件存在。

        引用形状已由场景契约校验；这里只接受同样的相对路径，通过阶段目录边界确认
        后返回解析出的绝对路径，避免把校准输入解析到 ``mock_data`` 之外。
        """
        if not isinstance(reference, str):
            raise MockDataPathError(
                "Mock 校准结果引用必须是字符串，"
                f"收到 {type(reference).__name__}"
            )
        if reference != reference.strip():
            raise MockDataPathError(
                f"Mock 校准结果引用不能包含首尾空白: {reference!r}"
            )
        parts = reference.split("/")
        if len(parts) != 3 or parts[0] != MOCK_DATA_DIRNAME:
            raise MockDataPathError(
                "Mock 校准结果引用必须是 mock_data/<阶段>/<文件名> 形式的"
                f"相对路径，收到 {reference!r}"
            )
        return self.require_result_path(coerce_mock_stage(parts[1]), parts[2])

    def _require_stage_file(
        self, stage: MockStage, filename: str, *, description: str
    ) -> Path:
        stage_directory = self.stage_dir(stage)
        return _require_file_in_stage(
            stage_directory / filename,
            stage=stage,
            stage_directory=stage_directory,
            mock_data_directory=self.mock_data_dir,
            project_root=self.root,
            description=description,
        )


DEFAULT_PATHS = PathService(Path(__file__).resolve().parents[2])
DEFAULT_MOCK_DATA_PATHS = MockDataPathService(DEFAULT_PATHS.project_root)

# 历史模块导出的常量保留为默认服务的只读快照，新的代码应注入 PathService。
PROJECT_ROOT = DEFAULT_PATHS.project_root
TEST_RESULTS_DIR = DEFAULT_PATHS.test_results_dir
CONFIG_FILE = DEFAULT_PATHS.config_file
CABLE_LOSS_FILE = DEFAULT_PATHS.cable_loss_file
ASSETS_DIR = DEFAULT_PATHS.assets_dir
ICONS_DIR = DEFAULT_PATHS.icons_dir
IMAGES_DIR = DEFAULT_PATHS.images_dir
TEMP_DIR = DEFAULT_PATHS.temp_dir
LOGS_DIR = DEFAULT_PATHS.logs_dir


def resolve_path(path_value: Optional[PathLike], default_path: Path) -> Path:
    """省略路径时使用项目默认路径，显式相对路径保持旧语义。"""
    if path_value is None:
        return default_path
    path = Path(path_value).expanduser()
    return path if path.is_absolute() else path.resolve()


def ensure_directory(path: PathLike) -> Path:
    """确保目录存在并返回 Path 对象。"""
    directory = Path(path)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def unique_directory_name(prefix: str) -> str:
    """生成带时间戳与随机后缀的目录名，避免同一秒内的输出互相覆盖。"""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{prefix}_{stamp}_{uuid4().hex[:8]}"


__all__ = [
    "ASSETS_DIR", "CABLE_LOSS_FILE",
    "CONFIG_FILE", "DEFAULT_MOCK_DATA_PATHS", "ICONS_DIR", "IMAGES_DIR", "LOGS_DIR",
    "MOCK_CONFIG_FILENAME", "MOCK_DATA_DIRNAME", "MOCK_READINGS_FILENAME",
    "MOCK_SCENARIO_FILENAME",
    "MOCK_STAGE_INDEX", "MockDataPathError", "MockDataPathService",
    "MockStage", "MockStageEntry", "PathLike",
    "DEFAULT_PATHS", "PathScope", "PathService", "PROJECT_ROOT",
    "SIMULATION_CONFIGS_DIRNAME", "SIMULATION_RESUME_ROOT_DIRNAME",
    "SIMULATION_ROOT_DIRNAME",
    "SIMULATION_RUNS_DIRNAME",
    "TEMP_DIR", "TEST_RESULTS_DIR",
    "coerce_mock_stage", "ensure_directory", "is_link_or_junction",
    "mock_measurement_type_for_stage",
    "mock_stage_entry", "mock_stage_for_measurement_type", "resolve_path",
    "same_absolute_path", "unique_directory_name",
]
