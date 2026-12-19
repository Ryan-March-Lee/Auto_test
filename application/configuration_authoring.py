"""正式运行配置文档的唯一生成入口（GUI 重构步骤 4）。

归属：application。
配置页只编辑一份面向现场硬件的组合文档；本服务用配置编辑段生成同一文档中的正式
``test_plan`` / ``run_mapping`` 段，使保存出的文件可以被
:class:`infrastructure.config.json_config_repository.JsonConfigurationRepository`
直接读取，而无需在加载时再做旧配置推断。

两个入口，同一实现：

- :meth:`ConfigurationAuthoringService.author` 接受 :class:`ConfigurationDraft`，
  是后续 ViewModel / 页面适配器使用的正式入口；
- :meth:`ConfigurationAuthoringService.author_document` 接受
  :class:`ConfigurationEditingDocument`（明确的配置编辑 DTO），是迁移期把仍在按文档
  读写的调用方接到本服务上的入口。两者最终都走同一套编写规则。

正式校验也在这个边界内：:meth:`ConfigurationAuthoringService.validate_document` 先
编写再调用 domain 的编写文档校验、正式运行校验与硬件连接校验，返回结构化的
:class:`application.configuration_editing.ValidationResult`。表现层只展示结果，不再
直接导入 ``domain.configuration.models`` / ``domain.configuration.rules`` 做正式校验。

约定：

- 表单缺失或非法的字段保持 ``None`` / 空列表，由正式校验在连接仪器前明确失败，
  不生成“待人工确认”的半成品。
- 用户显式选择的上电顺序、组间隔与漏极引用**原样**搬运到正式段：编辑段的
  ``power_supply_assignment.<group>.power_plan`` 冻结为 ``run_mapping`` 的
  ``dut_power_plan`` / ``driver_mode.power_plan``，``dut_config.drain_channel`` 写成
  ``test_plan.dut.drain_channel``（单条写对象、多条写列表，多漏极在测量时求和）。
  本服务不推断角色/顺序，也不按 ``CH1``/``CH2`` 猜漏极。
- 当前版本（1.2）正式段不再写通道 ``role``、``power_roles``、``power_channels``、
  ``connection`` 与 ``dut_power_channels``；每路由工作值/保护值只写 ``channel_settings``
  （无序集合）。
- 起止功率是新语义**主功放输入功率**：保存时在编辑段与正式段同时写入
  ``signal_source.power_reference = "dut_input"``，并保留/补齐
  ``driver_mode.estimated_gain_db``。已带正式段却缺少该标记的旧配置直接拒绝保存，
  不会再被自动换算；需要按当前模板重新创建。
- 当前版本（1.2）的功率扫描只写 ``signal_source.power_scan_plans`` 列表（每段
  ``start_power`` / ``step`` / ``stop_power``），不再写旧的三个标量。1.1 的单段标量
  在保存边界被包装成一段计划；计划与标量同时出现时拒绝，不选其中一个来源。
- authoring 同时是**版本门禁**：输入缺失版本（新建草稿）、等于当前版本，或属于可显式
  重写的 1.1 才允许保存；1.0、更高版本、未知版本，以及“无版本但含正式段或 1.0 遗留
  电源字段”的文档一律拒绝。版本判定唯一来源是
  :func:`classify_configuration_version`；1.1 在保存时由 authoring 重写为当前版本，
  但不会隐式修改文件；1.0 只读，只能按当前模板重新创建配置，authoring 不做隐式升级。
- 正式 ``run_mapping`` 的电源段是**集合** ``instruments.power_supplies.<supply_id>``：
  每台在上电计划里**实际使用**的电源各占一条，条目自带 ``label`` / ``model`` /
  ``full_code`` / ``device_key`` / ``visa_address``。快照只登记计划引用的电源，绑定了
  但没进计划的电源不会进快照。集合大小由计划与绑定共同决定，1 台和多台走同一条路径，
  不再有“只能登记一个本机电源”的限制。
- 通道参数按物理路由 ``(supply_id, channel)`` 标识，路由集合直接来自两组的
  ``power_plan.power_sequence``；不再另存“给驱放/功放固定分配某台电源”的表。DUT 的
  漏极与其他通道可以来自不同电源。同一物理通道在计划里重复时这里只写一条
  ``channel_settings``（集合语义），重复仍由编辑文档校验报告。
- 身份字段（``label`` / ``full_code`` / ``device_key``）只从该仪器自己的配置条目读取：
  信号源、频谱仪与每台电源的快照条目都带这组字段；条目缺少身份时写空，**不按地址、
  型号或显示名补全**，也不在运行期间回查设备表。
"""

from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping

from application.configuration_draft import ConfigurationDraft
from application.configuration_editing import ValidationIssue, ValidationResult
from application.errors import ConfigurationError
from domain.configuration.document import RunConfiguration
from domain.configuration.mapping import RunResourceMapping
from domain.configuration.plan import TestPlan
from domain.configuration.power import (
    CHANNEL_SETTING_FIELDS,
    DRIVER_GAIN_FIELD,
    DRIVER_MAX_INPUT_POWER_FIELD,
    INPUT_POWER_REFERENCE,
    LEGACY_POWER_SCAN_FIELDS,
    POWER_REFERENCE_REQUIRED_MESSAGE,
    POWER_SCAN_PLAN_FIELDS,
    SIGNAL_SOURCE_REFERENCE_FIELD,
)
from domain.configuration.rules import (
    validate_hardware_connections,
    validate_power_plan,
)
from domain.configuration.types import ConfigIssue
from domain.configuration.validation_document import validate_run_configuration
from domain.configuration.validation_plan import validate_test_plan
from domain.configuration.versions import (
    READABLE_SCHEMA_VERSIONS,
    RETIRED_SCHEMA_VERSIONS,
    REWRITABLE_SCHEMA_VERSIONS,
    SUPPORTED_SCHEMA_VERSION,
)

__all__ = [
    "ConfigurationAuthoringError",
    "ConfigurationAuthoringService",
    "ConfigurationEditingDocument",
    "ConfigurationVersionClassification",
    "ConfigurationVersionStatus",
    "EDITING_SECTION_FIELDS",
    "OFFICIAL_SCHEMA_VERSION",
    "author_official_configuration",
    "classify_configuration_version",
    "has_editing_section",
    "is_power_validation_issue",
    "parse_db_value",
]

# 写入版本只有一处来源（domain）；保留导出名，减少调用方改名。
OFFICIAL_SCHEMA_VERSION = SUPPORTED_SCHEMA_VERSION
_DB_VALUE_PATTERN = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*dB\s*$", re.IGNORECASE)
_ASSIGNMENT_GROUPS = ("dut_amplifier", "driver_amplifier")
# 配置编辑段字段（`ConfigurationDraft.to_document` 的键）。组合配置里只要出现任意
# 一个，就说明这份文件带编辑段，读取时必须执行 §6.1.1 的“正式段 == 重写结果”比对。
# 判据只有这一份：仓储层不另写字段清单，也不用某个单独字段（例如 test_frequencies）
# 充当“有没有编辑段”的标志。
EDITING_SECTION_FIELDS = frozenset(
    {
        "test_frequencies",
        "signal_source",
        "compression_point",
        "attenuator",
        "driver_mode",
        "dut_config",
        "instruments",
        "power_supply_assignment",
        "device_bindings",
    }
)
# 正式校验问题的稳定错误码：只标识来源边界，不随文案变化。
_CODE_POWER_PLAN = "configuration.power_plan"
_CODE_RUN_VALIDATION = "configuration.run_validation"
_CODE_HARDWARE_CONNECTIONS = "configuration.hardware_connections"
# 模板副本校验的来源码：模板不是编辑草稿，问题统一挂在“模板”这个边界上。
_CODE_TEMPLATE = "configuration.template"
# 独立电源页负责的正式校验路径（domain 在 ``path`` 上区分问题位置）。
# 页面归属按“电源字段”划分：同一个问题只由一个页面报告，测试参数/设备连接的故障
# 不会以“电源配置校验失败”的名义出现，也不会在参数页重复报告电源问题。
_POWER_ISSUE_PATH_PREFIXES = (
    "power_supply_assignment",
    "instruments.power_supplies",
    "run_mapping.power_supplies",
    "run_mapping.instruments.power_supplies",
    "run_mapping.dut_power_plan",
    "run_mapping.driver_mode.power_plan",
    "test_plan.dut.drain_channel",
    "test_plan.dut.channel_settings",
    "test_plan.dut.power_channels",
    "test_plan.driver_mode.channel_settings",
    "test_plan.driver_mode.power_plan",
)


def is_power_validation_issue(issue: ValidationIssue) -> bool:
    """这条正式校验问题是否归独立电源页负责。

    判据只有两个来源：问题来源码（上电计划）与 domain 给出的路径前缀。
    路径前缀覆盖运行校验与硬件连接校验里的电源段；其余问题归参数页。
    """
    if issue.code in (_CODE_POWER_PLAN,):
        return True
    path = issue.path or ""
    for prefix in _POWER_ISSUE_PATH_PREFIXES:
        if path == prefix or path.startswith(prefix + ".") or path.startswith(prefix + "["):
            return True
    return False


class ConfigurationAuthoringError(ConfigurationError):
    """当前表单无法如实表达为一份正式运行配置。

    这只用于“正式 schema 根本表达不了”的情况（例如版本门禁拒绝保存），缺失或非法
    字段仍写成 ``None`` / 空列表，交给正式校验报告，不在这里提前猜测或补默认值。
    ``path`` 是结构化错误位置，便于调用方把问题定位到 ``schema_version`` 或具体遗留字段。
    """

    def __init__(self, message: str, *, path: str = "configuration") -> None:
        super().__init__(message)
        self.path = path


@dataclass(frozen=True)
class ConfigurationEditingDocument:
    """明确的配置编辑 DTO：配置页读出的编辑段文档（迁移期文档入口）。

    形状就是 :meth:`ConfigurationDraft.to_document` 产出的键（外加调用方保留的其它
    顶层字段，例如配置页读到的未知块）；它既不是草稿，也不是正式文档，不含
    ``test_plan`` / ``run_mapping`` 的业务含义。保存、创建运行等旧调用方仍按文档读写，
    通过这个 DTO 接到配置编写服务，避免在表现层保留第二套编写规则。

    非对象输入（``None``、列表等）按空文档处理：这是旧编写入口的既有行为，服务不
    替调用方猜测“应该是对象”。
    """

    values: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.values, Mapping):
            raise TypeError(
                f"配置编辑文档必须是对象，收到 {type(self.values).__name__}"
            )
        # 输入快照：调用方在构造之后改写原字典或其中的嵌套集合，不能改变 DTO 的内容。
        # 这里与旧编写入口一样做深拷贝；DTO 一旦建立，表示的就是“交给服务的那一份”。
        object.__setattr__(self, "values", copy.deepcopy(dict(self.values)))

    @classmethod
    def from_mapping(
        cls, document: Mapping[str, Any] | None
    ) -> "ConfigurationEditingDocument":
        """把配置编辑文档收敛为 DTO；非对象输入按空文档处理。"""
        if isinstance(document, Mapping):
            return cls(values=dict(document))
        return cls()

    def to_mapping(self) -> dict[str, Any]:
        """输出可写的文档副本；调用方不能通过返回值改写 DTO 的内部状态。"""
        return copy.deepcopy(dict(self.values))


class ConfigurationVersionStatus(str, Enum):
    """配置文档的版本状态枚举；值同时是结构化分类结果中的稳定状态名。"""

    CURRENT = "current"
    UPGRADABLE = "upgradable"
    RETIRED = "retired"
    MISSING_NEW_DRAFT = "missing_new_draft"
    MISSING_LEGACY_DOCUMENT = "missing_legacy_document"
    UNKNOWN = "unknown"
    NEWER = "newer"


@dataclass(frozen=True)
class ConfigurationVersionClassification:
    """配置版本的唯一结构化分类结果；显式保存前只消费 :attr:`saveable`。"""

    status: ConfigurationVersionStatus
    code: str
    path: str
    message: str

    @property
    def saveable(self) -> bool:
        return self.status in (
            ConfigurationVersionStatus.CURRENT,
            ConfigurationVersionStatus.UPGRADABLE,
            ConfigurationVersionStatus.MISSING_NEW_DRAFT,
        )


def _schema_version_tuple(value: str) -> tuple[int, ...] | None:
    """把 ``"1.3"`` / ``"2.0"`` 这类点分数字串解析为可比较的整数元组。"""
    parts = value.split(".")
    if not parts or any(not part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def classify_configuration_version(
    document: Any,
) -> ConfigurationVersionClassification:
    """对配置文档的 ``schema_version`` 做唯一分类，不修改输入文档。

    覆盖当前版本、可升级旧版本、已退役版本、无版本新草稿、无版本旧文档、
    未知版本与更高版本；无版本分支先按正式运行段/1.0 遗留电源字段形状判定。
    版本集合只引用 domain 的既有常量，更高版本沿用点分数字元组比较语义。
    """
    values: Mapping[str, Any] = document if isinstance(document, Mapping) else {}
    version = values.get("schema_version")

    if version is None:
        if "test_plan" in values or "run_mapping" in values:
            return ConfigurationVersionClassification(
                ConfigurationVersionStatus.MISSING_LEGACY_DOCUMENT,
                "configuration.version.missing_legacy_document",
                "schema_version",
                "配置缺少 schema_version，但包含正式运行段，无法判定为旧文档；"
                f"请按当前模板重新创建配置（写入版本 {OFFICIAL_SCHEMA_VERSION}）",
            )
        retired_field_path = _legacy_power_field_path(values)
        if retired_field_path is not None:
            return ConfigurationVersionClassification(
                ConfigurationVersionStatus.MISSING_LEGACY_DOCUMENT,
                "configuration.version.missing_legacy_field",
                retired_field_path,
                "配置没有 schema_version，但包含 1.0 遗留电源字段；"
                f"请按当前模板重新创建配置（写入版本 {OFFICIAL_SCHEMA_VERSION}，"
                f"问题字段: {retired_field_path}）",
            )
        return ConfigurationVersionClassification(
            ConfigurationVersionStatus.MISSING_NEW_DRAFT,
            "configuration.version.missing_new_draft",
            "schema_version",
            f"配置缺少 schema_version（新草稿）；保存时写入 {OFFICIAL_SCHEMA_VERSION}",
        )

    if version == SUPPORTED_SCHEMA_VERSION:
        return ConfigurationVersionClassification(
            ConfigurationVersionStatus.CURRENT,
            "configuration.version.current",
            "schema_version",
            f"配置版本 {SUPPORTED_SCHEMA_VERSION}（当前版本）",
        )
    if version in READABLE_SCHEMA_VERSIONS and version in REWRITABLE_SCHEMA_VERSIONS:
        return ConfigurationVersionClassification(
            ConfigurationVersionStatus.UPGRADABLE,
            "configuration.version.upgradable",
            "schema_version",
            f"配置版本 {version}（保存时升级为 {OFFICIAL_SCHEMA_VERSION}）",
        )
    if version in RETIRED_SCHEMA_VERSIONS:
        return ConfigurationVersionClassification(
            ConfigurationVersionStatus.RETIRED,
            "configuration.version.retired",
            "schema_version",
            "1.0 配置只能查看，不能保存；请按当前模板重新创建配置（当前写入版本 "
            f"{OFFICIAL_SCHEMA_VERSION}）",
        )
    if isinstance(version, str):
        parsed = _schema_version_tuple(version)
        supported = _schema_version_tuple(SUPPORTED_SCHEMA_VERSION)
        if parsed is not None and supported is not None and parsed > supported:
            return ConfigurationVersionClassification(
                ConfigurationVersionStatus.NEWER,
                "configuration.version.newer",
                "schema_version",
                f"配置由更新版本写入（{version}），请升级程序；"
                f"当前支持 {SUPPORTED_SCHEMA_VERSION}",
            )
    return ConfigurationVersionClassification(
        ConfigurationVersionStatus.UNKNOWN,
        "configuration.version.unknown",
        "schema_version",
        f"配置版本 {version!r} 不能由当前程序保存；"
        f"当前写入版本是 {OFFICIAL_SCHEMA_VERSION}",
    )


class ConfigurationAuthoringService:
    """正式配置文档的唯一生成服务。

    服务无状态，调用方按需构造即可；它不读控件、不碰文件、不创建仪器，只把配置编辑
    数据写成正式 ``test_plan`` / ``run_mapping``。业务判据仍由 ``domain`` 的正式校验
    定义，这里只负责结构与字段的忠实转换。
    """

    def author(self, draft: ConfigurationDraft) -> dict[str, Any]:
        """把配置草稿写成正式配置文档。

        草稿是配置编辑阶段的唯一数据模型（步骤 3）；``to_document()`` 只输出编辑段，
        这里补齐 ``schema_version`` 并生成正式段。缺失值与空引用保持原样，交给正式
        校验报告，不在这里补默认设备或默认参数。
        """
        if not isinstance(draft, ConfigurationDraft):
            raise TypeError(
                f"draft 必须是 ConfigurationDraft，收到 {type(draft).__name__}"
            )
        return self.author_document(
            ConfigurationEditingDocument.from_mapping(draft.to_document())
        )

    def author_document(
        self, document: ConfigurationEditingDocument
    ) -> dict[str, Any]:
        """把一个配置编辑 DTO 写成正式配置文档。

        输入文档不会被修改；返回的是带 ``schema_version`` / ``test_plan`` /
        ``run_mapping`` 的新文档副本。缺失或非法字段只会导致正式校验失败，不会在这里
        抛异常。电源数量不再受“只能有一台”限制：分配引用了两台就生成两条电源条目。
        """
        if not isinstance(document, ConfigurationEditingDocument):
            raise TypeError(
                "document 必须是 ConfigurationEditingDocument，"
                f"收到 {type(document).__name__}"
            )
        values = document.to_mapping()
        _require_saveable_document(values)
        _reject_unmarked_legacy_document(values)
        _normalize_signal_source(values)
        _strip_legacy_editing_fields(values)
        _stamp_power_semantics(values)
        values["schema_version"] = OFFICIAL_SCHEMA_VERSION
        values["test_plan"] = _author_test_plan(values)
        values["run_mapping"] = _author_run_mapping(values)
        return values

    def save_block_reason(
        self, document: ConfigurationEditingDocument
    ) -> str | None:
        """返回这份编辑文档为什么不能保存；可保存时返回 ``None``。

        版本门禁与保存走同一个判据（:func:`_require_saveable_document`），界面在打开
        文档时用它切换到只读态，不需要另外复制一份版本规则。这里只回答“能不能写”，
        不尝试迁移，也不把 1.0 文档补成当前版本。
        """
        if not isinstance(document, ConfigurationEditingDocument):
            raise TypeError(
                "document 必须是 ConfigurationEditingDocument，"
                f"收到 {type(document).__name__}"
            )
        try:
            _require_saveable_document(document.to_mapping())
        except ConfigurationAuthoringError as failure:
            return str(failure)
        return None

    def classify_version(
        self, document: Mapping[str, Any] | None
    ) -> ConfigurationVersionClassification:
        """返回文档版本的结构化分类结果；委托唯一模块入口，供注入回调消费。"""
        return classify_configuration_version(document)

    def validate_template_document(
        self, document: Mapping[str, Any]
    ) -> ValidationResult:
        """纯内存校验一份**模板副本**的结构、域规则与编辑段 stale 一致性。

        根配置重建只接受一份可解析、正式段结构完整且与编辑段一致的模板：本方法只回答
        “这份模板能不能作为重建来源”，因此

        - 纯内存比较：不修改输入、不写盘、不调用仓储或任何保存入口；编辑段 stale
          判据复用 :meth:`stale_formal_sections`，可用 :meth:`author_document` 构造
          预期派生段，但不调用 ``author`` 或 ``save``；
        - 不执行硬件连接校验（模板不是现场装配，不能拿真机冲突拒绝重建）；
        - 不复制版本集合：根与 ``test_plan`` / ``run_mapping`` 的 ``schema_version``
          必须同为 :data:`OFFICIAL_SCHEMA_VERSION`，比较只引用这一既有常量；调用方的
          版本分类仍负责根版本的分类与用户提示，本方法独立作为模板契约使用。

        输入非对象、缺 ``test_plan`` / ``run_mapping`` 正式段、或段本身无法解析
        （``TestPlan`` / ``RunResourceMapping`` 解析抛 ``TypeError`` / ``ValueError`` /
        ``KeyError``）时，都会转成对应路径的结构化问题返回，异常不抛给控制器。正式段
        齐备后先核对版本一致性：根或任一正式段的版本缺失、为 1.1/未知/更高版本、或三者
        不同值时，在解析与域校验之前失败关闭，只在 ``schema_version`` /
        ``test_plan.schema_version`` / ``run_mapping.schema_version`` 上返回
        ``configuration.template`` 问题，模板不进入 ``author_document`` 或写盘。版本
        一致且为当前版本时调用 ``validate_test_plan`` 与
        ``validate_run_configuration(require_runnable=False)``，问题码统一为
        ``configuration.template``；``require_runnable=False`` 保证“尚未排序的空计划”
        这类可保存状态不被模板校验误拦。两处校验对同一字段会给出同一问题，投影后按
        ``(path, code, message, severity)`` 去重，用户不会看到重复行。

        域校验没有问题时，只有 :func:`has_editing_section` 为真的当前版本模板才执行
        stale 检查（纯正式模板不会被当作编辑文档）；检查沿用与读取边界相同的
        authoring 派生键投影，stale 问题映射为 ``configuration.template``，``path``
        保留为对应的 ``test_plan`` / ``run_mapping`` 段。authoring 对域上有效但编辑段
        自身无法重写的模板抛出的 :class:`ConfigurationAuthoringError` 也投影成该路径
        的 ``configuration.template`` 问题，不放宽现有结构/版本/域门禁。
        """
        issues: list[ValidationIssue] = []
        if not isinstance(document, Mapping):
            return ValidationResult(
                issues=(
                    ValidationIssue(
                        path="configuration",
                        code=_CODE_TEMPLATE,
                        message="配置模板必须是 JSON 对象（映射），收到 "
                        f"{type(document).__name__}",
                    ),
                )
            )
        sections: dict[str, Mapping[str, Any]] = {}
        for section, missing_message in (
            ("test_plan", "缺少正式测试方案配置段"),
            ("run_mapping", "缺少正式运行映射配置段"),
        ):
            data = document.get(section)
            if not isinstance(data, Mapping):
                issues.append(
                    ValidationIssue(
                        path=section, code=_CODE_TEMPLATE, message=missing_message
                    )
                )
                continue
            sections[section] = data
        if len(sections) != 2:
            return ValidationResult(issues=tuple(issues))

        version_issues = [
            _template_version_issue(path, found)
            for path, found in (
                ("schema_version", document.get("schema_version")),
                (
                    "test_plan.schema_version",
                    sections["test_plan"].get("schema_version"),
                ),
                (
                    "run_mapping.schema_version",
                    sections["run_mapping"].get("schema_version"),
                ),
            )
            if found != OFFICIAL_SCHEMA_VERSION
        ]
        if version_issues:
            # 版本不一致时解析/域校验的结论不可信：先失败关闭，不进入 author 或写盘。
            return ValidationResult(issues=tuple(issues + version_issues))

        try:
            plan = TestPlan.from_dict(sections["test_plan"])
        except (TypeError, ValueError, KeyError) as failure:
            issues.append(_template_parse_issue("test_plan", failure))
            plan = None
        try:
            mapping = RunResourceMapping.from_dict(sections["run_mapping"])
        except (TypeError, ValueError, KeyError) as failure:
            issues.append(_template_parse_issue("run_mapping", failure))
            mapping = None
        if plan is None or mapping is None:
            return ValidationResult(issues=tuple(issues))

        plan_result = validate_test_plan(plan)
        configuration_result = validate_run_configuration(
            RunConfiguration(plan, mapping), require_runnable=False
        )
        seen: set[tuple[str, str, str, str]] = set()
        for source in (
            *plan_result.errors,
            *plan_result.warnings,
            *configuration_result.errors,
            *configuration_result.warnings,
        ):
            issue = _validation_issue(source, _CODE_TEMPLATE)
            key = (issue.path, issue.code, issue.message, issue.severity)
            if key in seen:
                continue
            seen.add(key)
            issues.append(issue)
        if not issues and has_editing_section(document):
            try:
                stale_issues = self.stale_formal_sections(
                    ConfigurationEditingDocument.from_mapping(document)
                )
            except ConfigurationAuthoringError as failure:
                issues.append(
                    ValidationIssue(
                        path=failure.path or "configuration",
                        code=_CODE_TEMPLATE,
                        message=str(failure),
                    )
                )
            else:
                for stale in stale_issues:
                    issues.append(
                        ValidationIssue(
                            path=stale.path,
                            code=_CODE_TEMPLATE,
                            message=stale.message,
                            severity=stale.severity,
                        )
                    )
        return ValidationResult(issues=tuple(issues))

    def stale_formal_sections(
        self, document: ConfigurationEditingDocument
    ) -> tuple[ValidationIssue, ...]:
        """当前版本编辑文档的正式段是否与“用编辑段重新编写”的结果不一致。

        配置文件同时保存编辑段与派生段；若手改文件或写入中断，页面上的顺序与运行时的
        顺序会分叉。这里只比较 authoring 由编辑段派生的白名单语义键（见
        :func:`_normalized_section`）：非派生保留字段、运行元数据与未知字段不参与，
        键序/缩进不参与；缺失与显式 ``None`` 保持可区分。1.0/1.1 文档不参与该比对：
        1.0 只读，1.1 在保存时才重写为当前版本。输入文档不会被修改。
        """
        values = document.to_mapping()
        if values.get("schema_version") != OFFICIAL_SCHEMA_VERSION:
            return ()
        if "test_plan" not in values and "run_mapping" not in values:
            return ()
        authored = self.author_document(document)
        issues: list[ValidationIssue] = []
        for section in ("test_plan", "run_mapping"):
            if section not in values:
                continue
            if _normalized_section(values.get(section), section) != _normalized_section(
                authored.get(section), section
            ):
                issues.append(
                    ValidationIssue(
                        path=section,
                        code="configuration.stale_formal_sections",
                        message="正式段与编辑段不一致：文件可能被手改或写入中断；"
                        "请重新保存后再连接仪器",
                        severity="error",
                    )
                )
        return tuple(issues)

    def validate_document(
        self, document: ConfigurationEditingDocument
    ) -> ValidationResult:
        """编写并校验一份配置编辑文档，返回结构化的正式校验问题。

        这里只做编排：正式 ``test_plan`` / ``run_mapping`` 的判据仍由 domain 的
        ``validate_run_configuration`` 定义，硬件装配段的连接冲突仍由
        ``validate_hardware_connections`` 定义；编写文档里的上电计划与漏极引用也由
        domain 的 ``validate_power_plan`` 定义。本方法只把结果转成结构化问题，不复制、
        不改写任何判据。

        问题顺序与原页面一致：先上电计划/漏极，然后正式运行校验（错误 + 警告），
        最后硬件装配校验。页面通常只展示
        :attr:`ValidationResult.errors`，所以用户可见顺序仍是“计划问题在前、正式
        段问题居中、连接冲突在后”。编写失败（``ConfigurationError``）照常抛给调用方，
        不在这里改写成“校验问题”。
        """
        authored = self.author_document(document)
        # 注意：stale 检查不属于“当前编辑是否合法”。页面在保存前本来就持有上一版
        # 派生段，编辑段一旦变化它就必然过期；把 stale 当成本次校验错误会让正常编辑
        # 无法保存。需要 stale 的读取/创建运行边界显式调用 :meth:`stale_formal_sections`。
        # 驱放最大输入、功率语义标记等当前必填项都由正式校验统一报告。
        source_issues = (
            (
                validate_power_plan(authored),
                _CODE_POWER_PLAN,
            ),
        )
        run_issues = validate_run_configuration(
            RunConfiguration(
                TestPlan.from_dict(authored.get("test_plan") or {}),
                RunResourceMapping.from_dict(authored.get("run_mapping") or {}),
            )
        )
        connection_issues = validate_hardware_connections(authored)
        issues = (
            tuple(
                _validation_issue(issue, code)
                for result, code in source_issues
                for issue in (*result.errors, *result.warnings)
            )
            + tuple(
                _validation_issue(issue, _CODE_RUN_VALIDATION)
                for issue in (*run_issues.errors, *run_issues.warnings)
            )
            + tuple(
                _validation_issue(issue, _CODE_HARDWARE_CONNECTIONS)
                for issue in (*connection_issues.errors, *connection_issues.warnings)
            )
        )
        return ValidationResult(issues=issues)

    def validate_power_document(
        self, document: ConfigurationEditingDocument
    ) -> ValidationResult:
        """只返回独立电源页负责的正式校验问题。

        电源页展示的必须只是它自己的字段（通道参数、上电计划与漏极）；
        整份配置的其余问题归参数页。这样两个页面各报自己的一段，
        合起来仍是完整校验，不会把“测试频率非法”写成“电源配置校验失败”。
        """
        result = self.validate_document(document)
        return ValidationResult(
            issues=tuple(
                issue for issue in result.issues if is_power_validation_issue(issue)
            )
        )

    def validate_parameter_document(
        self, document: ConfigurationEditingDocument
    ) -> ValidationResult:
        """只返回参数页负责的正式校验问题（完整校验去掉电源段）。"""
        result = self.validate_document(document)
        return ValidationResult(
            issues=tuple(
                issue for issue in result.issues if not is_power_validation_issue(issue)
            )
        )


def author_official_configuration(
    config: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """把配置编辑文档写成正式配置文档（迁移期文档入口）。

    仅供尚未迁移到 :meth:`ConfigurationAuthoringService.author` 的调用方使用；它不读
    控件、不写文件，行为与原页面编写入口相同（该页面入口已在步骤 13 删除）。
    """
    return ConfigurationAuthoringService().author_document(
        ConfigurationEditingDocument.from_mapping(config)
    )


def has_editing_section(document: Mapping[str, Any] | None) -> bool:
    """这份组合文档是否带配置编辑段。

    读取边界用它决定是否执行 stale 比对（§6.1.1）：只有带编辑段的 1.1 组合文件才有
    “编辑段与派生段可能分叉”的问题；拆分的正式文件与运行快照不经过该判据。
    """
    if not isinstance(document, Mapping):
        return False
    return any(field in document for field in EDITING_SECTION_FIELDS)


def _validation_issue(issue: ConfigIssue, code: str) -> ValidationIssue:
    """把 domain 的配置问题投影为配置编辑结果里的结构化问题。

    domain 的问题只有 level / path / message，没有稳定错误码；码由来源边界给出
    （正式运行校验或硬件连接校验）。级别只取 ``warning``，其余按 ``error`` 处理，避免
    domain 新增级别时让表现层收到无法展示的值。
    """
    return ValidationIssue(
        path=issue.path or "configuration",
        code=code,
        message=issue.message,
        severity="warning" if issue.level == "warning" else "error",
    )


def _template_version_issue(path: str, found: Any) -> ValidationIssue:
    """模板根/正式段的版本必须同为当前写入版本；返回该路径上的结构化问题。

    只引用 :data:`OFFICIAL_SCHEMA_VERSION`（``SUPPORTED_SCHEMA_VERSION`` 的既有导出），
    不新造版本集合，也不改写模板里的版本字段。
    """
    return ValidationIssue(
        path=path,
        code=_CODE_TEMPLATE,
        message=(
            f"模板根/正式段版本必须同为当前 {OFFICIAL_SCHEMA_VERSION}；"
            f"{path} 实际为 {found!r}"
        ),
    )


def _template_parse_issue(section: str, failure: Exception) -> ValidationIssue:
    """把模板正式段解析失败转成该段路径上的结构化问题。

    ``TestPlan`` / ``RunResourceMapping`` 的 ``from_dict`` 对部分畸形输入会抛
    ``TypeError`` / ``ValueError`` / ``KeyError``；模板校验的职责是“拒绝重建”，不是把
    异常抛给控制器，因此统一落成 ``configuration.template`` 错误并保留原始说明。
    """
    detail = str(failure) or type(failure).__name__
    return ValidationIssue(
        path=section,
        code=_CODE_TEMPLATE,
        message=f"{section} 无法解析为正式配置段：{detail}",
    )


def parse_db_value(value: Any) -> float | None:
    """把 ``30dB`` 形式的表单值转为数值；非法值返回 ``None``。"""
    if not isinstance(value, str):
        return None
    match = _DB_VALUE_PATTERN.fullmatch(value)
    if not match:
        return None
    parsed = float(match.group(1))
    return parsed if math.isfinite(parsed) else None


def _require_saveable_document(document: Mapping[str, Any]) -> None:
    """保存版本门禁（v1.1 §6.11.3、§6.12 规则 20）。

    只消费 :func:`classify_configuration_version` 的结果：可保存的新草稿、当前版本与
    可重写的 1.1 放行；1.0、未知/更高版本、无版本但含正式段或 1.0 遗留电源字段的文档
    按分类给出的文案与路径拒绝。1.1 保存时由 authoring 重写为当前版本，不隐式修改原
    文件；1.0 只能按当前模板重新创建。
    """
    result = classify_configuration_version(document)
    if not result.saveable:
        raise ConfigurationAuthoringError(result.message, path=result.path)


def _legacy_power_field_path(document: Mapping[str, Any]) -> str | None:
    """返回第一个 1.0 遗留电源字段的路径；没有则返回 ``None``。"""
    for section in ("test_plan", "run_mapping"):
        block = _mapping(document.get(section))
        if section == "test_plan":
            dut = _mapping(block.get("dut"))
            driver = _mapping(block.get("driver_mode"))
            for key in ("power_roles", "power_channels"):
                if key in dut:
                    return f"test_plan.dut.{key}"
                if key in driver:
                    return f"test_plan.driver_mode.{key}"
        else:
            if "dut_power_channels" in block:
                return "run_mapping.dut_power_channels"
            if "power_channels" in _mapping(block.get("driver_mode")):
                return "run_mapping.driver_mode.power_channels"

    instruments = _mapping(document.get("instruments"))
    for supply_id, supply in _mapping(instruments.get("power_supplies")).items():
        for channel, channel_config in _mapping(
            _mapping(supply).get("channels")
        ).items():
            if "role" in _mapping(channel_config):
                return (
                    f"instruments.power_supplies.{supply_id}"
                    f".channels.{channel}.role"
                )

    assignments = _mapping(document.get("power_supply_assignment"))
    for group in _ASSIGNMENT_GROUPS:
        supplies = _mapping(_mapping(assignments.get(group)).get("supplies"))
        for slot, entry in supplies.items():
            item = _mapping(entry)
            if "name" in item and "supply_id" not in item:
                return (
                    f"power_supply_assignment.{group}.supplies.{slot}.name"
                )
    return None


def _reject_unmarked_legacy_document(document: Mapping[str, Any]) -> None:
    """拒绝已带正式段、却没有功率语义标记的旧配置。

    新草稿只有编辑段，缺少标记是正常状态，保存时由 :func:`_stamp_power_semantics`
    补齐；已带 ``test_plan`` 的文档说明它来自一份已保存的配置，此时缺少标记只能是
    旧配置。继续保存会把含义不明的历史功率静默当成 DUT 输入功率，因此在写盘前拒绝。
    """
    test_plan = document.get("test_plan")
    if not isinstance(test_plan, Mapping):
        return
    signal_source = _mapping(test_plan.get("signal_source"))
    if signal_source.get(SIGNAL_SOURCE_REFERENCE_FIELD) == INPUT_POWER_REFERENCE:
        return
    raise ConfigurationAuthoringError(
        POWER_REFERENCE_REQUIRED_MESSAGE,
        path=f"test_plan.signal_source.{SIGNAL_SOURCE_REFERENCE_FIELD}",
    )


def _stamp_power_semantics(document: dict[str, Any]) -> None:
    """给新保存的编辑段写上新功率语义标记与驱放参数占位键。

    - ``signal_source.power_reference`` 固定写成 :data:`INPUT_POWER_REFERENCE`：
      新草稿保存后，起止功率表示主功放输入功率。
    - ``driver_mode.estimated_gain_db`` 与 ``driver_mode.max_input_power`` 缺失时补
      ``None``。驱动关闭时它们不是必填项，但显式写键让“这份配置已按新语义保存”有
      稳定形状；用户填写的数值原样保留。
    """
    signal_source = document.get("signal_source")
    if not isinstance(signal_source, dict):
        signal_source = {}
        document["signal_source"] = signal_source
    signal_source[SIGNAL_SOURCE_REFERENCE_FIELD] = INPUT_POWER_REFERENCE
    driver_mode = document.get("driver_mode")
    if not isinstance(driver_mode, dict):
        driver_mode = {}
        document["driver_mode"] = driver_mode
    driver_mode.setdefault(DRIVER_GAIN_FIELD, None)
    driver_mode.setdefault(DRIVER_MAX_INPUT_POWER_FIELD, None)


def _strip_legacy_editing_fields(document: dict[str, Any]) -> None:
    """把 1.1 编辑段里残留的旧字段从写出内容中剥离。

    1.1 不再给器件固定分配电源：``power_supply_assignment.<组>.supplies`` 与
    ``power_supply_count`` 只属于旧编辑段，上电计划才是唯一来源；通道 ``role`` 也只
    属于 1.0 读取兼容。``dut_config.power_supply_count``（旧的“PA 单元数量”）同样退役：
    它从不进入正式段，读写两端都已删除。驱放供电方式（``driver_mode.power_source``）同理已退役：计划为
    空即自带供电，计划非空即由本机直流电源供电，不再另存一份选择。这里只改要写出的
    副本，不动调用方的文档。
    """
    driver_mode = document.get("driver_mode")
    if isinstance(driver_mode, dict):
        driver_mode.pop("power_source", None)
    dut_config = document.get("dut_config")
    if isinstance(dut_config, dict):
        dut_config.pop("power_supply_count", None)
    instruments = _mapping(document.get("instruments"))
    for supply in _mapping(instruments.get("power_supplies")).values():
        for channel in _mapping(_mapping(supply).get("channels")).values():
            if isinstance(channel, dict):
                channel.pop("role", None)
    assignments = _mapping(document.get("power_supply_assignment"))
    for group in _ASSIGNMENT_GROUPS:
        block = assignments.get(group)
        if isinstance(block, dict):
            block.pop("supplies", None)
            block.pop("power_supply_count", None)


_INSTRUMENT_ENTRY_FIELDS = (
    "label",
    "model",
    "full_code",
    "device_key",
    "visa_address",
)


def _project_mapping_fields(value: Any, projectors: Mapping[str, Any]) -> Any:
    """按显式白名单投影映射，不补造缺失键、不保留未知键。

    ``projectors`` 的值是 ``None``（深拷贝原值）或针对该键的投影函数。非映射原样
    深拷贝，避免把畸形结构悄悄规范成空映射；映射只复制真实存在的键，因此“缺失”与
    “显式 ``None``”保持可区分。
    """
    if not isinstance(value, Mapping):
        return copy.deepcopy(value)
    projected: dict[str, Any] = {}
    for key, projector in projectors.items():
        if key not in value:
            continue
        item = value[key]
        projected[key] = copy.deepcopy(item) if projector is None else projector(item)
    return projected


def _project_route(value: Any) -> Any:
    return _project_mapping_fields(value, {"supply_id": None, "channel": None})


def _project_drain_channel(value: Any) -> Any:
    if isinstance(value, list):
        return [
            _project_route(item) if isinstance(item, Mapping) else copy.deepcopy(item)
            for item in value
        ]
    return _project_route(value)


def _project_power_scan_plans(value: Any) -> Any:
    if not isinstance(value, list):
        return copy.deepcopy(value)
    plan_fields = {field: None for field in POWER_SCAN_PLAN_FIELDS}
    return [
        _project_mapping_fields(item, plan_fields)
        if isinstance(item, Mapping)
        else copy.deepcopy(item)
        for item in value
    ]


def _channel_setting_route_key(item: Any) -> tuple[str, str]:
    if not isinstance(item, Mapping):
        return ("", "")
    return (str(item.get("supply_id")), str(item.get("channel")))


def _project_channel_settings(value: Any) -> Any:
    if not isinstance(value, list):
        return copy.deepcopy(value)
    setting_fields = {field: None for field in sorted(CHANNEL_SETTING_FIELDS)}
    projected = [
        _project_mapping_fields(item, setting_fields)
        if isinstance(item, Mapping)
        else copy.deepcopy(item)
        for item in value
    ]
    return sorted(projected, key=_channel_setting_route_key)


def _project_power_sequence(value: Any) -> Any:
    if not isinstance(value, list):
        return copy.deepcopy(value)
    return [
        _project_route(item) if isinstance(item, Mapping) else copy.deepcopy(item)
        for item in value
    ]


def _project_power_plan(value: Any) -> Any:
    return _project_mapping_fields(
        value,
        {
            "power_sequence": _project_power_sequence,
            "inter_channel_delay_s": None,
        },
    )


def _project_instrument_entry(value: Any) -> Any:
    return _project_mapping_fields(
        value, {field: None for field in _INSTRUMENT_ENTRY_FIELDS}
    )


def _project_power_supplies(value: Any) -> Any:
    if not isinstance(value, Mapping):
        return copy.deepcopy(value)
    return {
        supply_id: _project_instrument_entry(entry)
        for supply_id, entry in value.items()
    }


def _project_instruments(value: Any) -> Any:
    return _project_mapping_fields(
        value,
        {
            "signal_generator": _project_instrument_entry,
            "spectrum_analyzer": _project_instrument_entry,
            "power_supplies": _project_power_supplies,
        },
    )


def _project_test_plan(value: Any) -> Any:
    return _project_mapping_fields(
        value,
        {
            "frequencies": lambda item: _project_mapping_fields(
                item, {"values": None}
            ),
            "signal_source": lambda item: _project_mapping_fields(
                item,
                {
                    "power_scan_plans": _project_power_scan_plans,
                    "unit": None,
                },
            ),
            "compression_point": lambda item: _project_mapping_fields(
                item, {"type": None}
            ),
            "attenuator": lambda item: _project_mapping_fields(
                item, {"value": None, "unit": None}
            ),
            "dut": lambda item: _project_mapping_fields(
                item,
                {
                    "max_input_power": None,
                    "drain_channel": _project_drain_channel,
                    "channel_settings": _project_channel_settings,
                },
            ),
            "driver_mode": lambda item: _project_mapping_fields(
                item,
                {
                    "enabled": None,
                    "channel_settings": _project_channel_settings,
                },
            ),
        },
    )


def _project_run_mapping(value: Any) -> Any:
    return _project_mapping_fields(
        value,
        {
            "instruments": _project_instruments,
            "driver_mode": lambda item: _project_mapping_fields(
                item,
                {
                    "enabled": None,
                    "power_plan": _project_power_plan,
                },
            ),
            "dut_power_plan": _project_power_plan,
        },
    )


def _normalized_section(value: Any, section: str) -> Any:
    """stale 比对用的 authoring 派生键白名单投影。

    - ``test_plan`` 只比较 ``frequencies.values``、``signal_source.power_scan_plans``
      与 ``signal_source.unit``、``compression_point.type``、``attenuator.value``/
      ``unit``、``dut.max_input_power``/``drain_channel``/``channel_settings``、
      ``driver_mode.enabled``/``channel_settings``；
    - ``run_mapping`` 只比较已知 ``instruments``（``signal_generator``/
      ``spectrum_analyzer``/``power_supplies`` 集合）、``driver_mode.enabled``/
      ``power_plan`` 与 ``dut_power_plan``；
    - 不比较 ``template``、``plan_id``、``frequencies.unit``、``notes``、
      ``run_id``/``run_datetime``/``operator``、``other_parameters`` 以及任何未知
      字段（包括已知映射结构内的未知键）；authoring 元数据
      ``signal_source.power_reference``、``driver_mode.estimated_gain_db``、
      ``driver_mode.max_input_power`` 沿用忽略语义；
    - ``channel_settings`` 按物理路由排序后比较（集合语义），其余列表顺序保持；
      每个已知映射按键白名单投影而不是整字典比较，只保留文档实际存在的键（缺失与
      显式 ``None`` 保持可区分）；值深拷贝后按 Python 数值相等语义比较（``2`` 与
      ``2.0`` 相等），不做字符串化。
    """
    if section == "test_plan":
        return _project_test_plan(value)
    if section == "run_mapping":
        return _project_run_mapping(value)
    return copy.deepcopy(value)


def _scan_plan_documents(value: Any) -> Any:
    """正式 ``test_plan`` 的功率扫描：只输出 ``power_scan_plans`` 列表。

    值原样透传（不做截断、补点、补键或默认段）：对象条目只复制成普通字典，未知字段
    保留，非对象元素原样保留；结构/数值问题交给正式校验按索引报告。把它们改写成
    ``{start_power: None, step: None, stop_power: None}`` 会让“未知字段”“元素不是对象”
    这类结构错误在正式校验前消失。缺失计划写 ``None`` 而不是伪造一段，避免把坏配置
    掩盖成“能用”。
    """
    if not isinstance(value, (list, tuple)):
        return None
    return [dict(item) if isinstance(item, Mapping) else item for item in value]


def _normalize_signal_source(values: dict[str, Any]) -> None:
    """把编辑段的功率扫描统一重写为当前 1.2 的列表形状。

    1.1 的 ``start_power`` / ``stop_power`` / ``step`` 只在保存边界包装成一段计划
    （保存动作本身就是用户对旧数值的确认）；1.2 文档原样保留 ``power_scan_plans``。
    两种形状同时出现时拒绝，而不是选一个来源继续运行；缺失或非法的计划不被补全，
    交给正式校验报告。这里不推断功率语义，也不改写数值。
    """
    section = values.get("signal_source")
    if not isinstance(section, Mapping):
        return
    legacy = [key for key in LEGACY_POWER_SCAN_FIELDS if key in section]
    if "power_scan_plans" in section:
        if legacy:
            raise ConfigurationAuthoringError(
                "signal_source 同时包含 power_scan_plans 与 "
                + "、".join(legacy)
                + "：功率扫描只能有一个来源",
                path="signal_source",
            )
        return
    if len(legacy) != len(LEGACY_POWER_SCAN_FIELDS):
        return
    normalized = {
        key: value
        for key, value in section.items()
        if key not in LEGACY_POWER_SCAN_FIELDS
    }
    normalized["power_scan_plans"] = [
        {
            "start_power": section.get("start_power"),
            "step": section.get("step"),
            "stop_power": section.get("stop_power"),
        }
    ]
    values["signal_source"] = normalized


def _author_test_plan(document: Mapping[str, Any]) -> dict[str, Any]:
    signal_source = _mapping(document.get("signal_source"))
    compression = _mapping(document.get("compression_point"))
    attenuator = _mapping(document.get("attenuator"))
    dut_config = _mapping(document.get("dut_config"))
    driver_mode = _mapping(document.get("driver_mode"))
    # 编辑段没有这一项时沿用已加载正式段里的取值：``other_parameters`` 不在页面上
    # 编辑，但手工写进配置的现场参数不能因为一次“保存”就消失。
    other_parameters = document.get("other_parameters")
    if other_parameters is None:
        other_parameters = _mapping(document.get("test_plan")).get("other_parameters")
    return {
        "schema_version": OFFICIAL_SCHEMA_VERSION,
        "template": False,
        "plan_id": "gui-configuration",
        "frequencies": {
            "values": _frequencies(document.get("test_frequencies")),
            "unit": "GHz",
        },
        "signal_source": {
            "power_scan_plans": _scan_plan_documents(
                signal_source.get("power_scan_plans")
            ),
            "unit": "dBm",
            "power_reference": signal_source.get(
                SIGNAL_SOURCE_REFERENCE_FIELD, INPUT_POWER_REFERENCE
            ),
        },
        "compression_point": {"type": compression.get("type")},
        "attenuator": {
            "value": parse_db_value(attenuator.get("type")),
            "unit": "dB",
        },
        "dut": {
            "max_input_power": dut_config.get("max_input_power"),
            # 漏极是用户配置的测量引用，原样冻结（单条对象或路由列表）；authoring
            # 不按通道名推断，也不把多漏极拆开。
            "drain_channel": copy.deepcopy(dut_config.get("drain_channel")),
            "channel_settings": _author_channel_settings(document, "dut_amplifier"),
        },
        "driver_mode": {
            "enabled": bool(driver_mode.get("enabled")),
            "estimated_gain_db": driver_mode.get(DRIVER_GAIN_FIELD),
            "max_input_power": driver_mode.get(DRIVER_MAX_INPUT_POWER_FIELD),
            "channel_settings": _author_channel_settings(document, "driver_amplifier"),
        },
        "other_parameters": copy.deepcopy(_mapping(other_parameters)),
    }


def _author_run_mapping(document: Mapping[str, Any]) -> dict[str, Any]:
    instruments = _mapping(document.get("instruments"))
    signal_generator = _mapping(instruments.get("signal_generator"))
    spectrum_analyzer = _mapping(instruments.get("spectrum_analyzer"))
    return {
        "schema_version": OFFICIAL_SCHEMA_VERSION,
        "template": False,
        "run_id": None,
        "run_datetime": None,
        "operator": None,
        "instruments": {
            "signal_generator": _author_instrument_entry(signal_generator),
            "spectrum_analyzer": _author_instrument_entry(spectrum_analyzer),
            "power_supplies": _author_power_supply_entries(document),
        },
        "driver_mode": {
            "enabled": bool(_mapping(document.get("driver_mode")).get("enabled")),
            "power_plan": _author_power_plan(document, "driver_amplifier"),
        },
        "dut_power_plan": _author_power_plan(document, "dut_amplifier"),
        "notes": None,
    }


def _author_instrument_entry(instrument: Mapping[str, Any]) -> dict[str, Any]:
    """信号源/频谱仪的运行快照条目：冻结型号、缩写码、完整设备码、设备键与地址。

    身份字段只从该仪器自己的配置条目读取；条目缺少身份时写空，由正式校验在连接前报错，
    不按地址或型号去猜设备。未启用的条目只冻结身份、不写连接地址。
    """
    return {
        "label": instrument.get("label"),
        "model": instrument.get("model"),
        "full_code": instrument.get("full_code"),
        "device_key": instrument.get("device_key"),
        "visa_address": (
            instrument.get("address") if instrument.get("enabled", True) else None
        ),
    }


def _author_power_plan(document: Mapping[str, Any], group: str) -> Any:
    """原样冻结一组的编辑段上电计划。

    缺少 ``power_plan`` 键按空计划处理（迁移产物与尚未排序的 1.1 文档）；键存在但
    形状非法时原样写出，交给正式校验报告，不在这里补空序列或 ``0.0``。
    """
    assignment = _mapping(
        _mapping(document.get("power_supply_assignment")).get(group)
    )
    if "power_plan" not in assignment:
        return {"power_sequence": [], "inter_channel_delay_s": 0.0}
    return copy.deepcopy(assignment.get("power_plan"))


def _author_channel_settings(
    document: Mapping[str, Any], group: str
) -> list[dict[str, Any]]:
    """按物理路由写出 ``channel_settings``：路由两段平铺 + 工作值/保护值。

    路由就是该组上电计划里的有序通道：计划是“哪些电源的哪些通道给哪个器件上电”的
    唯一来源，不再另写一份按器件固定分配电源的表。顺序无关（集合语义）；这里按计划
    顺序稳定输出，同一物理路由只写一条（计划内重复由编辑文档校验负责报告）。缺少
    工作值时写 ``None``，让运行校验在连接前明确失败，不补默认电压/电流。
    """
    settings: list[dict[str, Any]] = []
    for supply_id, channel in _power_plan_routes(document, group):
        channel_config = _mapping(_supply_channels(document, supply_id).get(channel))
        settings.append(
            {
                "supply_id": supply_id,
                "channel": channel,
                "voltage": _setting(channel_config, "voltage", "value"),
                "current": _setting(channel_config, "current", "value"),
                "voltage_protection": _setting(channel_config, "voltage", "protection"),
                "current_protection": _setting(channel_config, "current", "protection"),
                "unit_voltage": "V",
                "unit_current": "A",
            }
        )
    return settings


def _power_plan_routes(
    document: Mapping[str, Any], group: str
) -> list[tuple[str, str]]:
    """一组上电计划引用的物理路由，按计划顺序去重。

    只收集可解析的路由：缺失电源、非法路由形状留给正式校验报告，不在这里猜测成某台
    电源/某个通道。
    """
    plan = _mapping(
        _mapping(_mapping(document.get("power_supply_assignment")).get(group)).get(
            "power_plan"
        )
    )
    sequence = plan.get("power_sequence")
    if not isinstance(sequence, (list, tuple)):
        return []
    routes: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in sequence:
        if not isinstance(item, Mapping):
            continue
        supply_id = item.get("supply_id")
        channel = item.get("channel")
        if (
            not isinstance(supply_id, str)
            or not supply_id.strip()
            or "/" in supply_id
            or not isinstance(channel, str)
            or not channel.strip()
            or "/" in channel
        ):
            continue
        route = (supply_id.strip(), channel.strip())
        if route in seen:
            continue
        seen.add(route)
        routes.append(route)
    return routes


def _setting(channel: Mapping[str, Any], section: str, key: str) -> Any:
    value = _mapping(channel.get(section)).get(key)
    return value if _is_finite_number(value) else None


def _supply_channels(document: Mapping[str, Any], supply_name: Any) -> Mapping[str, Any]:
    if not isinstance(supply_name, str):
        return {}
    supplies = _mapping(_mapping(document.get("instruments")).get("power_supplies"))
    return _mapping(_mapping(supplies.get(supply_name)).get("channels"))


def _used_supply_ids(document: Mapping[str, Any]) -> list[str]:
    """按上电顺序返回**实际使用**的 ``supply_id``（去重）。

    电源只由两组的 ``power_plan.power_sequence`` 引用；计划里没出现的电源即使已绑定，
    也不会进入运行快照。漏极由运行校验约束为 DUT 计划成员，因此不需要单独登记。
    """
    names: list[str] = []
    for group in _ASSIGNMENT_GROUPS:
        for supply_id, _channel in _power_plan_routes(document, group):
            if supply_id not in names:
                names.append(supply_id)
    return names


def _author_power_supply_entries(document: Mapping[str, Any]) -> dict[str, Any]:
    """生成正式 ``run_mapping.instruments.power_supplies``：每台**实际使用**的电源一条。

    条目自带身份（``label`` / ``model`` / ``full_code`` / ``device_key``）和地址，历史查看
    与重现不再回查设备注册表。身份只从该电源自己的配置条目读取，不按地址或型号推断。
    """
    supplies = _mapping(_mapping(document.get("instruments")).get("power_supplies"))
    entries: dict[str, Any] = {}
    for supply_id in _used_supply_ids(document):
        supply = _mapping(supplies.get(supply_id))
        entries[supply_id] = {
            "label": supply.get("label"),
            "model": supply.get("model"),
            "full_code": supply.get("full_code"),
            "device_key": supply.get("device_key"),
            "visa_address": supply.get("address"),
        }
    return entries


def _frequencies(value: Any) -> list[Any]:
    # 保留原始元素，让正式校验发现非法频率；不静默丢弃表单/文件中的坏值。
    return list(value) if isinstance(value, list) else []


def _is_finite_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}
