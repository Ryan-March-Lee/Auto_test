"""两个配置页的读取、共享草稿、校验、持久化与只读同步控制器。

本模块只拥有呈现层配置状态：当前配置文档、两个页面窄端口、共享
:class:`ConfigurationEditor`、保存/加载错误以及最近一次命名快照。它可以读取注入的
配置端口、在配置缺失时请求模板，合并/校验/回填两页片段，并保存正式配置或命名快照；
不访问运行、仪器端口或 worker。保存成功或命名快照加载成功后，只通过显式会话回调
通知会话层重新判断旧运行上下文是否仍可复用，并发布命名快照的 Mock 身份。

两个页面始终共享同一份 ``config`` 草稿对象。版本只读结论来自 application 的
authoring 服务（经注入的版本分类回调消费结构化结果）；Mock/仿真只读原因由协调器
查询后传入，控制器不感知运行状态。控制器记录草稿来源（磁盘/内存）以对无版本磁盘
文档失败关闭，不自行复制版本集合或字符串版本比较。
"""

from __future__ import annotations

import copy
import math
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

from application.dto.configuration_migration import (
    ConfigurationMigrationFailureStage,
    ConfigurationMigrationOutcome,
    ConfigurationMigrationPreview,
    ConfigurationMigrationResult,
    ConfigurationMigrationResultStatus,
    ConfigurationMigrationSourceKind,
    thaw_value,
)
from application.dto.configuration_snapshots import validate_configuration_name
from application.errors import ConfigurationError
from application.ports.configuration_snapshots import (
    ConfigurationSaveOutcome,
    ConfigurationSnapshot,
    ConfigurationSnapshotRepository,
)

from .config_projection import ConfigBackfillError
from .configuration_editor import ConfigurationEditor, apply_config_to_pages

MOCK_SIMULATION_READ_ONLY_REASON = (
    "Mock 仿真配置：参数固定只读，不能保存配置或连接真实仪器；"
    "点击“连接仪器”进入仿真运行"
)

_MISSING_SCHEMA_VERSION_DISK_BLOCK_REASON = (
    "配置缺少 schema_version，无法判定为旧文档，不能保存；请按当前模板重新创建配置"
)

_RETIRED_NAMED_SNAPSHOT_REASON = (
    "配置快照版本 1.0 已停止支持，不能加载；请按当前模板重新创建配置"
)

_MIGRATION_PENDING_SAVE_BLOCK_MESSAGE = (
    "配置存在待确认的升级预览，请先确认或处理升级后再保存"
)

_UPGRADABLE_SAVE_BLOCK_MESSAGE = (
    "配置版本 1.1 尚未确认升级预览，不能静默升级保存；"
    "请打开升级预览并确认后再保存"
)

_TEST_CONFIG_PAGE_MEMBERS = (
    "validate",
    "build_config",
    "apply_config",
    "set_run_status",
    "driver_mode_requested",
)

_POWER_PAGE_MEMBERS = (
    "validate",
    "build_config",
    "apply_config",
)


@runtime_checkable
class TestConfigurationPagePort(Protocol):
    """配置页必须向编辑控制器提供的窄接口。"""

    def validate(self) -> bool:
        """校验当前表单；返回是否可以通过。"""

    def build_config(self, base: Any = None) -> dict[str, Any]:
        """按当前控件值组装配置，``base`` 为组装基线。"""

    def apply_config(self, config: dict[str, Any]) -> None:
        """把冻结配置回填到控件；失败时抛出 ``ConfigBackfillError``。"""

    def set_run_status(self, text: str) -> None:
        """显示当前运行状态文本。"""

    def driver_mode_requested(self) -> bool:
        """返回用户当前选择的驱动功放模式。"""


@runtime_checkable
class PowerConfigurationPagePort(Protocol):
    """独立电源页向编辑控制器提供的窄接口。"""

    def validate(self) -> bool:
        """校验电源片段；返回是否可以通过。"""

    def build_config(self, base: Any = None) -> dict[str, Any]:
        """把电源片段合并进 ``base`` 编辑文档并返回。"""

    def apply_config(self, config: dict[str, Any]) -> None:
        """把编辑文档里的电源字段回填到控件；失败时抛出 ``ConfigBackfillError``。"""


class ConfigurationEditingController:
    """配置读取、草稿编辑与持久化的唯一所有者；运行状态仍归协调器。"""

    def __init__(
        self,
        configuration: Any | None = None,
        *,
        configuration_provider: Callable[[], Any] | None = None,
        configuration_template: Callable[[], Mapping[str, Any]] | None = None,
        configuration_snapshots: ConfigurationSnapshotRepository | None = None,
        configuration_author: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        configuration_version_classifier: Callable[[Mapping[str, Any]], Any],
        configuration_template_validator: Callable[[Mapping[str, Any]], Any],
        read_only_reason: Callable[[], str | None],
        simulation_active: Callable[[], bool],
        log: Callable[[str], Any],
        warn: Callable[[str, str], Any],
        configuration_changed: Callable[[], Any] | None = None,
        configuration_persisted: Callable[[], Any] | None = None,
        configuration_loaded: Callable[[str | None], Any] | None = None,
        configuration_migration_preview: Callable[..., Any] | None = None,
        configuration_migration_execute_root: Callable[..., Any] | None = None,
        configuration_migration_execute_snapshot: Callable[..., Any] | None = None,
        configuration_migration_changed: Callable[[], Any] | None = None,
    ) -> None:
        if configuration is None and configuration_provider is None:
            raise TypeError("配置编辑控制器必须显式注入配置端口或其提供器")
        if configuration_provider is not None and not callable(configuration_provider):
            raise TypeError("配置端口提供器必须可调用")
        if not callable(read_only_reason) or not callable(simulation_active):
            raise TypeError("配置编辑控制器必须显式注入只读结论与仿真状态查询")
        if configuration_author is not None and not callable(configuration_author):
            raise TypeError("配置文档编写器必须可调用")
        if not callable(configuration_version_classifier):
            raise TypeError("配置版本分类器必须可调用")
        if not callable(configuration_template_validator):
            raise TypeError("配置模板校验器必须可调用")
        if configuration_persisted is not None and not callable(configuration_persisted):
            raise TypeError("配置持久化会话回调必须可调用")
        if configuration_loaded is not None and not callable(configuration_loaded):
            raise TypeError("配置加载会话回调必须可调用")
        for name, callback in (
            ("configuration_migration_preview", configuration_migration_preview),
            ("configuration_migration_execute_root", configuration_migration_execute_root),
            (
                "configuration_migration_execute_snapshot",
                configuration_migration_execute_snapshot,
            ),
            ("configuration_migration_changed", configuration_migration_changed),
        ):
            if callback is not None and not callable(callback):
                raise TypeError(f"{name} 必须可调用")
        self._configuration = configuration
        self._configuration_provider = configuration_provider
        self._configuration_template = configuration_template
        self.configuration_snapshots = configuration_snapshots
        self._configuration_author = configuration_author
        self._configuration_version_classifier = configuration_version_classifier
        self._configuration_template_validator = configuration_template_validator
        self._configuration_migration_preview = configuration_migration_preview
        self._configuration_migration_execute_root = configuration_migration_execute_root
        self._configuration_migration_execute_snapshot = (
            configuration_migration_execute_snapshot
        )
        self._configuration_migration_changed = configuration_migration_changed
        self._read_only_reason = read_only_reason
        self._simulation_active = simulation_active
        self._log = log
        self._warn = warn
        self._configuration_changed = configuration_changed
        self._configuration_persisted = configuration_persisted
        self._configuration_loaded = configuration_loaded
        self.seeded_configuration_from_template = False
        self.configuration_draft_origin: str = "memory"
        # 根配置文件是否已从磁盘成功读取；命名快照/模板 seed 草稿不置位，避免把
        # 1.0 命名快照误当成可重建的根配置。
        self._root_configuration_loaded = False
        self.last_version_classification: Any | None = None
        self._version_block_reason: str | None = None
        self.test_config_page: TestConfigurationPagePort | None = None
        self.power_page: PowerConfigurationPagePort | None = None
        self.configuration_editor: ConfigurationEditor | None = None
        self.config: dict[str, Any] = {}
        self.last_save_error: Exception | None = None
        self.last_load_error: Exception | None = None
        self.last_configuration_snapshot: ConfigurationSnapshot | None = None
        self._migration_preview: ConfigurationMigrationPreview | None = None
        self._migration_result: ConfigurationMigrationResult | None = None
        self._migration_message: str = ""
        self._migration_pending: bool = False
        self._migration_context: dict[str, Any] | None = None
        self._root_migration_source: dict[str, Any] | None = None

    def notify_configuration_changed(self) -> None:
        """草稿提交后通知会话门面刷新依赖配置的展示。"""
        if self._configuration_changed is not None:
            self._configuration_changed()

    def _notify_configuration_persisted(self) -> None:
        """通知会话接口：旧运行上下文可能已与当前配置语义不一致。"""
        if self._configuration_persisted is not None:
            self._configuration_persisted()

    def _notify_safely(self, failure_label: str, action: Callable[[], Any]) -> bool:
        """持久化成功后的会话通知与展示同步失败只记录。

        ``save_configuration`` / ``load_named_configuration`` 的返回值只表达文件
        事实；页面回调失败不能让调用方以为“没有保存/加载”，否则界面会重复写入或
        丢弃已经生效的 Mock 身份。
        """
        try:
            action()
        except (AttributeError, RuntimeError, TypeError) as failure:
            self._log(f"{failure_label}: {failure}")
            return False
        return True

    def bind_test_config_page(self, page: Any) -> None:
        """登记配置页；页面只需实现 :class:`TestConfigurationPagePort` 的能力。"""
        missing = [
            name for name in _TEST_CONFIG_PAGE_MEMBERS if not callable(getattr(page, name, None))
        ]
        if missing:
            raise TypeError("配置页缺少协调器所需能力: " + ", ".join(missing))
        self.test_config_page = page

    def bind_power_page(self, page: Any) -> None:
        """登记独立电源页；片段仍合并进同一份编辑草稿。"""
        missing = [
            name for name in _POWER_PAGE_MEMBERS if not callable(getattr(page, name, None))
        ]
        if missing:
            raise TypeError("电源配置页缺少协调器所需能力: " + ", ".join(missing))
        self.power_page = page

    def _require_test_config_page(self) -> TestConfigurationPagePort:
        page = self.test_config_page
        if page is None:
            raise RuntimeError("未登记配置页，无法读写界面配置")
        return page

    def _configuration_port(self) -> Any:
        """延迟解析配置端口；会话类测试无需装配与本次读取无关的仓储。"""
        if self._configuration_provider is not None:
            return self._configuration_provider()
        return self._configuration

    def _classify_configuration_version(self, document: Mapping[str, Any]) -> Any:
        return self._configuration_version_classifier(document)

    @staticmethod
    def _classification_status(result: Any) -> Any:
        status = getattr(result, "status", None)
        return getattr(status, "value", status)

    def _is_disk_missing_version(self, result: Any) -> bool:
        return self._classification_status(result) in (
            "missing_new_draft",
            "missing_legacy_document",
        )

    def _version_block_for(self, result: Any, origin: str) -> str | None:
        status = self._classification_status(result)
        message = str(getattr(result, "message", ""))
        if origin == "disk" and status in (
            "missing_new_draft",
            "missing_legacy_document",
        ):
            if status == "missing_legacy_document":
                return message
            return _MISSING_SCHEMA_VERSION_DISK_BLOCK_REASON
        if bool(getattr(result, "saveable", False)):
            return None
        return message

    def _mark_memory_draft(self) -> None:
        self.configuration_draft_origin = "memory"
        self._root_configuration_loaded = False
        self.last_version_classification = None
        self._version_block_reason = None
        self._clear_migration_state()

    @property
    def migration_pending(self) -> bool:
        """当前 1.1 文档是否存在尚未确认的迁移预览。"""
        return self._migration_pending

    @property
    def migration_preview(self) -> ConfigurationMigrationPreview | None:
        """当前待确认的迁移预览 DTO；无预览时为 ``None``。"""
        return self._migration_preview

    @property
    def migration_result(self) -> ConfigurationMigrationResult | None:
        """最近一次迁移执行结果 DTO；未执行或已取消时为 ``None``。"""
        return self._migration_result

    @property
    def migration_message(self) -> str:
        """最近一次迁移确认后的用户可见结果文案。"""
        return self._migration_message

    @property
    def migration_validation_issues(self) -> tuple[Any, ...]:
        """最近一次迁移结果携带的校验问题（仅写后核对等场景）。"""
        result = self._migration_result
        return () if result is None else result.validation_issues

    def _notify_migration_state_changed(self) -> None:
        """在状态写入后通知协调器刷新迁移状态观察者。"""
        if self._configuration_migration_changed is None:
            return
        self._notify_safely(
            "配置迁移状态通知失败", self._configuration_migration_changed
        )

    def _clear_migration_state(self, *, keep_root_source: bool = False) -> None:
        """清除待确认预览与执行结果；只在 pending 变化时通知观察者。"""
        changed = self._migration_pending
        self._migration_preview = None
        self._migration_result = None
        self._migration_message = ""
        self._migration_context = None
        self._migration_pending = False
        if not keep_root_source:
            self._root_migration_source = None
        if changed:
            self._notify_migration_state_changed()

    def _begin_migration_preview(
        self,
        document: Mapping[str, Any],
        source_kind: ConfigurationMigrationSourceKind | str,
        context: Mapping[str, Any] | None = None,
    ) -> ConfigurationMigrationPreview | None:
        """生成并保存待确认预览；输入只读副本，不写盘。"""
        preview_callback = self._configuration_migration_preview
        if preview_callback is None:
            self._clear_migration_state()
            return None
        try:
            preview = preview_callback(
                copy.deepcopy(dict(document)),
                source_kind=source_kind,
            )
        except (ConfigurationError, ValueError, OSError) as failure:
            self._migration_message = f"生成配置升级预览失败: {failure}"
            self._warn("配置升级", self._migration_message)
            self._log(f"生成配置升级预览失败: {failure}")
            self._clear_migration_state()
            return None
        if not isinstance(preview, ConfigurationMigrationPreview):
            self._migration_message = "生成配置升级预览失败: 返回值不是迁移预览"
            self._warn("配置升级", self._migration_message)
            self._clear_migration_state()
            return None
        self._migration_preview = preview
        self._migration_result = None
        self._migration_message = ""
        migration_context = dict(context or {})
        migration_context["document"] = copy.deepcopy(dict(document))
        migration_context["kind"] = str(getattr(source_kind, "value", source_kind))
        self._migration_context = migration_context
        if migration_context["kind"] == ConfigurationMigrationSourceKind.ROOT.value:
            self._root_migration_source = copy.deepcopy(dict(document))
        pending = preview.outcome is ConfigurationMigrationOutcome.UPGRADE_AVAILABLE
        changed = self._migration_pending != pending
        self._migration_pending = pending
        if changed:
            self._notify_migration_state_changed()
        return preview

    def request_configuration_migration_preview(self) -> bool:
        """为当前 1.1 文档重新生成待确认预览；不修改草稿、文件或运行状态。"""
        if self._configuration_migration_preview is None:
            self._warn("配置升级", "未装配配置迁移预览服务")
            return False
        if self._migration_pending and self._migration_preview is not None:
            return True
        if self._migration_context is not None:
            return True
        if not self._root_configuration_loaded or self.configuration_draft_origin != "disk":
            self._warn("配置升级", "当前配置不是可升级的磁盘根配置 1.1，未生成升级预览")
            return False
        source_document = self._root_migration_source
        if not isinstance(source_document, Mapping):
            source_document = self.config
        classification = self._classify_configuration_version(source_document)
        if self._classification_status(classification) != "upgradable":
            self._warn("配置升级", "当前配置不是可升级的 1.1 文档，未生成升级预览")
            return False
        preview = self._begin_migration_preview(
            source_document,
            ConfigurationMigrationSourceKind.ROOT,
            {"root": True},
        )
        return preview is not None and preview.outcome is ConfigurationMigrationOutcome.UPGRADE_AVAILABLE

    def cancel_configuration_migration(self) -> bool:
        """取消当前待确认预览；保持草稿与文件不变，允许稍后重新发起预览。"""
        if self._migration_preview is None and not self._migration_pending:
            return False
        self._clear_migration_state(keep_root_source=True)
        return True

    @staticmethod
    def _format_migration_issues(result: ConfigurationMigrationResult) -> str:
        return "；".join(
            f"{issue.path}: {issue.message}" if issue.path else issue.message
            for issue in result.validation_issues
        )

    def _migration_written_document(
        self,
        *,
        confirm_power_reference: bool,
        driver_max_input_power: Any,
    ) -> dict[str, Any] | None:
        """用受确认参数重建候选，或允许的重读取得已写入文档。

        结果 DTO 不带新文档；候选由同一预览服务以已绑定的源文档与确认参数生成，
        指纹必须仍等于待确认预览的指纹。候选不可得时才允许经既有读取端口重读，
        并只接受分类为当前版本的文档。两者都不可得时返回 ``None``，调用方不得把
        已写入的部分成功误报成未写入，也不得保留待确认状态允许重复执行。
        """
        context = self._migration_context
        preview = self._migration_preview
        if context is None or preview is None:
            return None
        source_document = context.get("document")
        if (
            self._configuration_migration_preview is not None
            and isinstance(source_document, Mapping)
        ):
            try:
                candidate_preview = self._configuration_migration_preview(
                    copy.deepcopy(dict(source_document)),
                    source_kind=context.get("kind", "root"),
                    confirm_power_reference=confirm_power_reference is True,
                    driver_max_input_power=driver_max_input_power,
                )
            except (ConfigurationError, ValueError, OSError):
                candidate_preview = None
            if (
                isinstance(candidate_preview, ConfigurationMigrationPreview)
                and candidate_preview.source_fingerprint == preview.source_fingerprint
                and isinstance(candidate_preview.candidate_document, Mapping)
            ):
                candidate = thaw_value(candidate_preview.candidate_document)
                if isinstance(candidate, dict):
                    return candidate

        kind = context.get("kind")
        document: Any = None
        try:
            if kind == "snapshot":
                snapshot = context.get("snapshot")
                if snapshot is not None and self.configuration_snapshots is not None:
                    document = self.configuration_snapshots.load(
                        snapshot.configuration_path
                    )
            else:
                document = self._configuration_port().load()
        except (ConfigurationError, OSError, ValueError, TypeError):
            document = None
        if isinstance(document, Mapping) and self._classification_status(
            self._classify_configuration_version(document)
        ) == "current":
            return copy.deepcopy(dict(document))
        return None

    def _partial_success_message(self, result: ConfigurationMigrationResult) -> str:
        if result.failure_stage is ConfigurationMigrationFailureStage.AUDIT:
            return "升级已写入但审计失败，备份已保留"
        if (
            result.failure_stage
            is ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION
        ):
            return "升级已写入但写后校验未通过，备份已保留"
        reason = result.failure_reason
        return (
            reason.message
            if reason is not None
            else "升级已部分完成，但存在未完成的步骤"
        )

    def _apply_root_migration_success(
        self,
        result: ConfigurationMigrationResult,
        *,
        confirm_power_reference: bool,
        driver_max_input_power: Any,
    ) -> None:
        written = self._migration_written_document(
            confirm_power_reference=confirm_power_reference,
            driver_max_input_power=driver_max_input_power,
        )
        backfill_error: ConfigBackfillError | None = None
        if written is not None:
            draft = copy.deepcopy(written)
            try:
                self.commit_draft(draft)
            except ConfigBackfillError as failure:
                backfill_error = failure
                self.config = draft
                self.push_config_to_pages()
            classification = self._classify_configuration_version(self.config)
            self.configuration_draft_origin = "disk"
            self._root_configuration_loaded = True
            self.last_version_classification = classification
            self._version_block_reason = self._version_block_for(classification, "disk")
            self.last_load_error = None
        self.last_save_error = None
        self._migration_result = result
        if result.status is ConfigurationMigrationResultStatus.PARTIAL_SUCCESS:
            self._migration_message = self._partial_success_message(result)
        else:
            self._migration_message = "配置已升级到 1.2"
        if written is None:
            self._migration_message += "；升级已写入但无法重建升级后的草稿，请重新打开配置"
        if backfill_error is not None:
            self._migration_message += f"；升级已写入但页面回填失败: {backfill_error}"
        self._migration_preview = None
        self._migration_context = None
        self._root_migration_source = None
        changed = self._migration_pending
        self._migration_pending = False
        if changed:
            self._notify_migration_state_changed()
        if written is not None:
            self._notify_safely(
                "配置已升级，但只读状态同步失败",
                lambda: self.sync_page_read_only(self.simulation_read_only_reason()),
            )
            self._notify_safely(
                "配置已升级，但会话失效通知失败",
                self._notify_configuration_persisted,
            )
            self._notify_safely(
                "配置已升级，但界面变更通知失败",
                self.notify_configuration_changed,
            )

    def _apply_snapshot_migration_success(
        self,
        result: ConfigurationMigrationResult,
        *,
        confirm_power_reference: bool,
        driver_max_input_power: Any,
    ) -> None:
        context = self._migration_context or {}
        written = self._migration_written_document(
            confirm_power_reference=confirm_power_reference,
            driver_max_input_power=driver_max_input_power,
        )
        backfill_error: ConfigBackfillError | None = None
        if written is not None:
            try:
                draft = copy.deepcopy(written)
                prepare_projection = context.get("prepare_projection")
                if prepare_projection is not None:
                    prepare_projection(draft)
                self.commit_draft(draft)
            except (ConfigBackfillError, ValueError, TypeError, RuntimeError) as failure:
                backfill_error = failure
                self.config = copy.deepcopy(written)
                self.push_config_to_pages()
            classification = self._classify_configuration_version(self.config)
            self.configuration_draft_origin = "disk"
            self._root_configuration_loaded = False
            self.last_version_classification = classification
            self._version_block_reason = self._version_block_for(classification, "disk")
            self.last_configuration_snapshot = None
            self.last_load_error = None
        self.last_save_error = None
        self._migration_result = result
        if result.status is ConfigurationMigrationResultStatus.PARTIAL_SUCCESS:
            self._migration_message = self._partial_success_message(result)
        else:
            self._migration_message = "配置快照已升级到 1.2"
        if written is None:
            self._migration_message += "；升级已写入但无法重建升级后的草稿，请重新打开配置"
        if backfill_error is not None:
            self._migration_message += f"；升级已写入但页面回填失败: {backfill_error}"
        mock_name = context.get("mock_name")
        self._migration_preview = None
        self._migration_context = None
        changed = self._migration_pending
        self._migration_pending = False
        if changed:
            self._notify_migration_state_changed()
        if written is not None:
            if self._configuration_loaded is not None:
                self._notify_safely(
                    "配置快照已升级，但 Mock 身份通知失败",
                    lambda: self._configuration_loaded(mock_name),
                )
            self._notify_safely(
                "配置快照已升级，但只读状态同步失败",
                lambda: self.sync_page_read_only(self.simulation_read_only_reason()),
            )
            self._notify_safely(
                "配置快照已升级，但会话失效通知失败",
                self._notify_configuration_persisted,
            )
            self._notify_safely(
                "配置快照已升级，但界面变更通知失败",
                self.notify_configuration_changed,
            )
            self._log("已加载配置快照: 升级到 1.2")

    def confirm_configuration_migration(
        self,
        *,
        confirm_power_reference: bool = False,
        driver_max_input_power: Any = None,
    ) -> bool:
        """以绑定的同一预览指纹执行一次迁移；不刷新预览绕过执行时过期检查。"""
        preview = self._migration_preview
        context = self._migration_context
        if not self._migration_pending or preview is None or context is None:
            self._warn("配置升级", "当前没有待确认的配置升级预览")
            return False
        if driver_max_input_power is not None:
            try:
                finite_power = (
                    not isinstance(driver_max_input_power, bool)
                    and isinstance(driver_max_input_power, (int, float))
                    and math.isfinite(float(driver_max_input_power))
                )
            except OverflowError:
                finite_power = False
            if not finite_power:
                self._warn("配置升级", "最大输入功率必须是有限数值")
                return False
        kind = context.get("kind")
        if kind == "snapshot":
            executor = self._configuration_migration_execute_snapshot
        else:
            executor = self._configuration_migration_execute_root
        if executor is None:
            self._warn("配置升级", "未装配配置迁移执行服务")
            return False
        try:
            if kind == "snapshot":
                snapshot = context.get("snapshot")
                if snapshot is None:
                    raise ValueError("缺少命名快照元数据")
                result = executor(
                    preview,
                    snapshot=snapshot,
                    confirmed=True,
                    confirm_power_reference=confirm_power_reference is True,
                    driver_max_input_power=driver_max_input_power,
                )
            else:
                result = executor(
                    preview,
                    confirmed=True,
                    confirm_power_reference=confirm_power_reference is True,
                    driver_max_input_power=driver_max_input_power,
                )
        except (ConfigurationError, ValueError, OSError) as failure:
            self._migration_message = f"配置升级失败: {failure}"
            self._warn("配置升级", self._migration_message)
            self._log(f"配置升级失败: {failure}")
            return False
        if not isinstance(result, ConfigurationMigrationResult):
            self._migration_message = "配置升级失败: 执行服务未返回迁移结果"
            self._warn("配置升级", self._migration_message)
            return False
        written = result.status in (
            ConfigurationMigrationResultStatus.SUCCEEDED,
            ConfigurationMigrationResultStatus.PARTIAL_SUCCESS,
        )
        if not written:
            self._migration_result = result
            reason = result.failure_reason
            self._migration_message = (
                reason.message
                if reason is not None
                else "配置升级失败，未写入配置"
            )
            self._log(self._migration_message)
            return False
        if kind == "snapshot":
            self._apply_snapshot_migration_success(
                result,
                confirm_power_reference=confirm_power_reference,
                driver_max_input_power=driver_max_input_power,
            )
        else:
            self._apply_root_migration_success(
                result,
                confirm_power_reference=confirm_power_reference,
                driver_max_input_power=driver_max_input_power,
            )
        return True

    def load_configuration(self) -> dict[str, Any]:
        """读取当前配置；仅配置缺失时用模板生成，其它失败不拿模板掩盖。"""
        try:
            configuration = self._configuration_port()
        except Exception as failure:  # noqa: BLE001 - 提供器装配失败不是配置文件缺失
            self._warn("配置加载", f"无法加载配置文件: {failure}")
            self.config = {}
            self.seeded_configuration_from_template = False
            self._mark_memory_draft()
        else:
            self._load_configuration_port(configuration)
        self.sync_page_read_only(self.simulation_read_only_reason())
        return self.config

    def _load_configuration_port(self, configuration: Any) -> None:
        """读取已解析的配置端口；仅 ``load()`` 的缺文件异常触发模板回退。"""
        try:
            self.config = dict(configuration.load())
        except FileNotFoundError:
            self._mark_memory_draft()
            self.config = self._seed_configuration_from_template(configuration)
        except Exception as failure:  # noqa: BLE001 - 读取失败必须让用户看到，而不是带着旧配置运行
            self._warn("配置加载", f"无法加载配置文件: {failure}")
            self.config = {}
            self.seeded_configuration_from_template = False
            self._mark_memory_draft()
        else:
            self.seeded_configuration_from_template = False
            classification = self._classify_configuration_version(self.config)
            block_reason = self._version_block_for(classification, "disk")
            self.configuration_draft_origin = "disk"
            self._root_configuration_loaded = True
            self.last_version_classification = classification
            self._version_block_reason = block_reason
            if self._is_disk_missing_version(classification):
                reason = block_reason or _MISSING_SCHEMA_VERSION_DISK_BLOCK_REASON
                self._warn("配置加载", reason)
                self.config = {}
                self.seeded_configuration_from_template = False
                self.last_load_error = ConfigurationError(reason)
                self._clear_migration_state()
            elif (
                self._classification_status(classification) == "upgradable"
                and self._configuration_migration_preview is not None
            ):
                self._begin_migration_preview(
                    self.config,
                    ConfigurationMigrationSourceKind.ROOT,
                    {"root": True},
                )
            else:
                self._clear_migration_state()

    def _read_template_copy(self) -> Any:
        """读取默认配置模板的独立副本；不写盘，也不改写加载器返回的对象。"""
        loader = self._configuration_template
        if loader is None:
            raise RuntimeError("未装配默认配置模板")
        template = loader()
        if isinstance(template, Mapping):
            return copy.deepcopy(dict(template))
        return copy.deepcopy(template)

    def _seed_configuration_from_template(self, configuration: Any) -> dict[str, Any]:
        """从只读模板生成本机当前配置；失败时告警并返回空草稿。"""
        self._mark_memory_draft()
        self.seeded_configuration_from_template = False
        if self._configuration_template is None:
            self._warn("配置加载", "当前配置不存在，且未装配默认配置模板")
            return {}
        try:
            template = dict(self._read_template_copy())
            if not template:
                raise ValueError("默认配置模板为空")
            configuration.save(template)
        except (OSError, ValueError, TypeError) as failure:
            self._warn("配置加载", f"当前配置不存在，且未能从默认模板生成: {failure}")
            return {}
        self.seeded_configuration_from_template = True
        return template

    def _is_retired_disk_configuration(self) -> bool:
        """根配置文件是否为从磁盘读取的已停止支持版本文档。

        命名快照加载成功后也置 ``configuration_draft_origin="disk"``，所以仅凭来源与
        分类不足以判定“根配置需要重建”；必须叠加根配置文件已读取的状态。
        """
        return (
            self._root_configuration_loaded
            and self.configuration_draft_origin == "disk"
            and self._classification_status(self.last_version_classification)
            == "retired"
        )

    def configuration_rebuild_required(self) -> bool:
        """当前草稿是否为已停止支持的磁盘 1.0 根配置，需要用户显式按模板重建。"""
        return self._is_retired_disk_configuration()

    def rebuild_configuration_from_template(self) -> bool:
        """用户显式把已停止支持的磁盘 1.0 根配置按当前模板备份后重建。

        只接受“磁盘来源且注入分类为停止支持”的根配置；先读取模板副本（不写盘），
        再用注入分类确认模板为当前版本、用注入校验回调确认结构/域规则无问题，
        最后才经配置端口唯一 ``save`` 走仓储备份后写回。任一失败都只告警，不改原
        文件、草稿、页面或版本状态。写盘成功后页面回填失败时保留原只读状态，返回
        ``False`` 并提示重新打开配置，不把“已写入”报成“未写入”。
        """
        if not self.configuration_rebuild_required():
            self._warn(
                "配置重建",
                "当前配置不是已停止支持的磁盘 1.0 根配置，不能按模板重建",
            )
            return False
        if self._configuration_template is None:
            self._warn("配置重建", "未装配默认配置模板，无法按当前模板重建配置")
            return False
        try:
            template = self._read_template_copy()
        except (OSError, ValueError, TypeError) as failure:
            self._warn("配置重建", f"无法读取配置模板，未重建配置: {failure}")
            return False
        if not isinstance(template, Mapping):
            self._warn("配置重建", "配置模板根节点必须是对象（映射），未重建配置")
            return False
        classification = self._classify_configuration_version(template)
        if self._classification_status(classification) != "current":
            message = str(getattr(classification, "message", "") or "")
            detail = f": {message}" if message else ""
            self._warn("配置重建", f"配置模板版本不是当前版本，未重建配置{detail}")
            return False
        try:
            validation = self._configuration_template_validator(template)
        except (OSError, ValueError, TypeError, KeyError) as failure:
            self._warn("配置重建", f"配置模板校验失败，未重建配置: {failure}")
            return False
        issues = getattr(validation, "issues", None)
        if issues is None:
            self._warn("配置重建", "配置模板校验结果不可判定，未重建配置")
            return False
        try:
            issue_list = tuple(issues)
        except TypeError:
            self._warn("配置重建", "配置模板校验结果不可判定，未重建配置")
            return False
        if issue_list:
            messages = []
            for issue in issue_list:
                path = getattr(issue, "path", None)
                message = getattr(issue, "message", None)
                if message is None:
                    message = str(issue)
                messages.append(f"{path}: {message}" if path else str(message))
            self._warn(
                "配置重建",
                "配置模板校验未通过，未重建配置: " + "；".join(messages),
            )
            return False
        try:
            configuration = self._configuration_port()
            configuration.save(dict(template))
        except (OSError, ValueError, TypeError) as failure:
            self._warn("配置重建", f"按模板重建配置失败，原配置保持不变: {failure}")
            return False
        try:
            self.commit_draft(copy.deepcopy(dict(template)))
        except ConfigBackfillError as failure:
            # 写盘已经成功：不能把“已写入”报成“未写入”，也不清空版本只读状态伪造成功。
            message = (
                "配置已按模板写入，但页面回填失败，请重新打开配置: "
                f"{failure}"
            )
            self.last_save_error = ConfigurationError(message)
            self._warn("配置重建", message)
            return False
        self.seeded_configuration_from_template = False
        self.configuration_draft_origin = "disk"
        self._root_configuration_loaded = True
        self.last_version_classification = classification
        self._version_block_reason = None
        self.last_load_error = None
        self.last_save_error = None
        self._notify_safely(
            "配置已按模板重建，但只读状态同步失败",
            lambda: self.sync_page_read_only(self.simulation_read_only_reason()),
        )
        self._notify_safely(
            "配置已按模板重建，但会话失效通知失败", self._notify_configuration_persisted
        )
        self._notify_safely(
            "配置已按模板重建，但界面变更通知失败", self.notify_configuration_changed
        )
        return True

    def editing_read_only_reason(self) -> str | None:
        """当前编辑文档为何只读；版本阻断原因优先于注入的只读结论。"""
        if self._version_block_reason is not None:
            return self._version_block_reason
        return self._read_only_reason()

    def simulation_read_only_reason(self) -> str | None:
        """协调器查询到的 Mock/仿真只读原因；控制器不读取运行状态。"""
        return MOCK_SIMULATION_READ_ONLY_REASON if self._simulation_active() else None

    def sync_page_read_only(self, simulation_reason: str | None = None) -> str | None:
        """同步版本只读与 Mock 只读；返回版本门禁原因。"""
        reason = self.editing_read_only_reason()
        if self.configuration_editor is not None:
            self.configuration_editor.set_read_only(reason, simulation_reason=simulation_reason)
            return reason
        page = self.test_config_page
        if page is not None:
            setter = getattr(page, "set_read_only", None)
            if callable(setter):
                setter(reason)
            simulation_setter = getattr(page, "set_simulation_mode", None)
            if callable(simulation_setter):
                simulation_setter(simulation_reason is not None, simulation_reason)
        power = self.power_page
        if power is not None:
            setter = getattr(power, "set_read_only", None)
            if callable(setter):
                setter(reason or simulation_reason)
        return reason

    def build_configuration_from_ui(self) -> dict[str, Any]:
        """按“测试配置页 → 电源页”的固定顺序合并同一份草稿。"""
        if self.configuration_editor is not None:
            return self.configuration_editor.build_config(self.config)
        page = self._require_test_config_page()
        config = page.build_config(self.config)
        power = self.power_page
        if power is not None:
            config = power.build_config(config)
        return config

    def validate_configuration(self) -> bool:
        """先合并并回推当前读数，再逐页校验各自负责的字段。"""
        page = self.test_config_page
        if page is None:
            return False
        self.update_configuration_from_ui()
        if not page.validate():
            return False
        power = self.power_page
        if power is not None and not power.validate():
            return False
        return True

    def update_configuration_from_ui(self) -> dict[str, Any]:
        """用页面读数替换草稿；版本只读或 Mock 会话保持原文档不变。"""
        if self.editing_read_only_reason() is not None or self._simulation_active():
            return self.config
        self.config = self.build_configuration_from_ui()
        self.push_config_to_pages()
        return self.config

    def push_config_to_pages(self) -> None:
        """让两页持有与控制器相同的配置对象，避免出现两份草稿。"""
        for page in (self.test_config_page, self.power_page):
            if page is not None:
                page.config = self.config

    def author_current_draft(self) -> dict[str, Any]:
        """按当前 schema 规范化共享草稿；供会话装配使用，不读写页面。"""
        if self._configuration_author is None:
            raise RuntimeError("配置文档编写器未装配")
        return self._configuration_author(self.config)

    def capture_editing_state(self) -> dict[str, Any]:
        """记录共享草稿与页面持有的配置对象，供会话事务发布失败时恢复。

        这里只保存引用，不解释配置，也不触达控件；页面能力仍归配置编辑控制器。
        """
        return {
            "config": self.config,
            "page_configs": tuple(
                (page, getattr(page, "config", None))
                for page in (self.test_config_page, self.power_page)
            ),
        }

    def restore_editing_state(self, snapshot: Mapping[str, Any]) -> None:
        """直接恢复提交前的配置对象；页面恢复失败只记录，不覆盖事务结论。"""
        self.config = snapshot["config"]
        for page, page_config in snapshot["page_configs"]:
            if page is None:
                continue
            try:
                page.config = page_config
            except (AttributeError, RuntimeError, TypeError, ValueError) as failure:
                self._log(f"恢复页面配置副本失败: {failure}")

    def apply_draft(self, draft: dict[str, Any]) -> None:
        """原子回填一份已准备的草稿；任一回填失败时两页一起回滚。"""
        if self.configuration_editor is not None:
            self.configuration_editor.apply_config(draft)
        else:
            apply_config_to_pages([self.test_config_page, self.power_page], draft, log=self._log)

    def commit_draft(self, draft: dict[str, Any]) -> None:
        """回填成功后提交为两页共享的草稿对象。"""
        self.apply_draft(draft)
        self.config = draft
        self.push_config_to_pages()

    def apply_run_configuration(self, prepared: Any) -> bool:
        """深拷贝运行冻结快照并回填，保证后续编辑不污染运行契约。"""
        if self.test_config_page is None:
            return False
        config = getattr(prepared, "hardware_config", None)
        if not isinstance(config, dict):
            self._log("运行缺少可展示的硬件配置快照；配置页未回填")
            return False
        applier = getattr(self.test_config_page, "apply_config", None)
        if applier is None:
            self._log("配置页不支持回填冻结配置；配置页未回填")
            return False
        try:
            draft = copy.deepcopy(config)
            self.commit_draft(draft)
        except ConfigBackfillError as failure:
            self._log(f"冻结配置同步到配置页失败: {failure}")
            return False
        except Exception as failure:  # noqa: BLE001 - 展示失败不阻断运行契约，但必须可见
            self._log(f"冻结配置同步到配置页出现未预期错误: {failure}")
            return False
        self._mark_memory_draft()
        self.sync_page_read_only(self.simulation_read_only_reason())
        return True

    def _upgradable_save_gate_error(self) -> ConfigurationError | None:
        """源版本仍为 1.1 时在 author/持久化前拒绝保存并恢复待升级入口。"""
        classification = self._classify_configuration_version(self.config)
        if self._classification_status(classification) != "upgradable":
            return None
        self.request_configuration_migration_preview()
        return ConfigurationError(_UPGRADABLE_SAVE_BLOCK_MESSAGE)

    def save_configuration(self) -> bool:
        """把当前配置写为正式配置；失败时保留 :attr:`last_save_error`。

        先在应用边界生成正式文档，校验失败就不会写盘；再经配置端口交给仓储原子写入。
        版本门禁先于字段改写执行，因此 1.0 只读文档不会在这里被迁移或写盘；1.1 文档
        或待确认升级预览也在此拒绝，必须经升级预览确认后才写回，不调用 author 重写。
        Mock/仿真配置同样拒绝保存。本方法只持久化配置，不创建或切换运行；成功后仅通过
        会话回调通知协调器重新判断旧运行上下文是否可复用。
        """
        if self._migration_pending:
            self.last_save_error = ConfigurationError(
                _MIGRATION_PENDING_SAVE_BLOCK_MESSAGE
            )
            return False
        if self._simulation_active():
            self.last_save_error = ConfigurationError(MOCK_SIMULATION_READ_ONLY_REASON)
            return False
        if self._version_block_reason is not None:
            self.last_save_error = ConfigurationError(self._version_block_reason)
            return False
        upgradable_gate = self._upgradable_save_gate_error()
        if upgradable_gate is not None:
            self.last_save_error = upgradable_gate
            return False
        try:
            if self._configuration_author is None:
                raise RuntimeError("配置文档编写器未装配")
            self.config = self._configuration_author(self.config)
            self.push_config_to_pages()
            self._configuration_port().save(self.config)
        except Exception as failure:  # noqa: BLE001 - 界面需要原始原因，写入失败不得静默
            self.last_save_error = failure
            return False
        self.last_save_error = None
        # 写盘已经成功：会话失效标记必须先更新，展示同步失败只记录。
        self._notify_safely(
            "配置已保存，但会话失效通知失败", self._notify_configuration_persisted
        )
        self._notify_safely(
            "配置已保存，但只读状态同步失败",
            lambda: self.sync_page_read_only(self.simulation_read_only_reason()),
        )
        return True

    def save_named_configuration(
        self,
        display_name: str,
        *,
        rack_slots: Mapping[str, int] | None = None,
    ) -> ConfigurationSaveOutcome:
        """保存用户命名的可复用配置快照，不创建执行上下文。

        命名快照是可继续编辑的配置草稿：保存前合并两页当前读数，只要求测试配置页
        字段校验通过，不要求电源上电计划已经达到可运行状态。当前工作配置与命名快照
        是两次持久化；前者成功、后者失败时返回部分成功结果，保留“当前配置已保存，
        快照未保存”的事实。
        """
        self.last_configuration_snapshot = None
        if self._migration_pending:
            failure = ConfigurationError(
                _MIGRATION_PENDING_SAVE_BLOCK_MESSAGE
            )
            self.last_save_error = failure
            return ConfigurationSaveOutcome(False, None, failure)
        if self._simulation_active():
            failure = RuntimeError(MOCK_SIMULATION_READ_ONLY_REASON)
            self.last_save_error = failure
            return ConfigurationSaveOutcome(False, None, failure)
        upgradable_gate = self._upgradable_save_gate_error()
        if upgradable_gate is not None:
            self.last_save_error = upgradable_gate
            return ConfigurationSaveOutcome(False, None, upgradable_gate)
        try:
            validate_configuration_name(display_name)
        except (TypeError, ValueError) as failure:
            self.last_save_error = failure
            return ConfigurationSaveOutcome(False, None, failure)
        if self.configuration_snapshots is None:
            failure = RuntimeError("配置快照仓储未装配")
            self.last_save_error = failure
            return ConfigurationSaveOutcome(False, None, failure)
        errors = self.input_errors()
        if errors:
            failure = ValueError("；".join(errors.values()))
            self.last_save_error = failure
            return ConfigurationSaveOutcome(False, None, failure)
        self.update_configuration_from_ui()
        page = self.test_config_page
        if page is None or not page.validate():
            failure = ValueError("配置校验未通过，未保存当前配置或命名快照")
            self.last_save_error = failure
            return ConfigurationSaveOutcome(False, None, failure)
        if not self.save_configuration():
            return ConfigurationSaveOutcome(False, None, self.last_save_error)
        try:
            if rack_slots:
                snapshot = self.configuration_snapshots.save(
                    display_name, self.config, rack_slots=rack_slots
                )
            else:
                snapshot = self.configuration_snapshots.save(display_name, self.config)
        except (OSError, ValueError) as failure:
            # 当前配置已经写成功：结果必须保留“部分成功”的事实。
            self.last_configuration_snapshot = None
            self.last_save_error = RuntimeError(
                f"当前工作配置已保存，但命名配置快照未保存: {failure}"
            )
            return ConfigurationSaveOutcome(True, None, self.last_save_error)
        self.last_configuration_snapshot = snapshot
        self.last_save_error = None
        return ConfigurationSaveOutcome(True, snapshot, None)

    def _snapshot_metadata_for_path(self, path: str | Path) -> ConfigurationSnapshot | None:
        """按配置文件路径查找快照元数据，用于识别内置模板与原地升级目标。"""
        repository = self.configuration_snapshots
        if repository is None:
            return None
        try:
            entries = repository.list()
        except (OSError, ValueError, TypeError):
            return None
        try:
            target = Path(path).expanduser()
        except TypeError:
            return None
        try:
            resolved_target = target.resolve()
        except OSError:
            resolved_target = target
        for snapshot in entries or ():
            configuration_path = getattr(snapshot, "configuration_path", None)
            if configuration_path is None:
                continue
            candidate = Path(configuration_path).expanduser()
            if candidate == target:
                return snapshot
            try:
                if candidate.resolve() == resolved_target:
                    return snapshot
            except OSError:
                continue
        return None

    def load_named_configuration(
        self,
        path: str | Path,
        *,
        mock_name: str | None = None,
        prepare_projection: Callable[[dict[str, Any]], None] | None = None,
    ) -> bool:
        """加载用户明确选择的配置快照，只更新编辑草稿，不创建执行上下文。

        会话兼容性门禁由仿真会话在调用前完成；本方法只拥有仓储读取、深拷贝、投影、
        原子回填、错误状态与成功通知。已停止支持的 1.0 快照在投影与回填前拒绝加载，
        不改草稿、页面或版本状态，也不写入任何持久化入口。``mock_name`` 是仿真会话
        已识别的 Mock 身份，仅通过加载回调交还会话层，控制器不据此访问运行状态。
        """
        self.last_load_error = None
        if self.configuration_snapshots is None:
            self.last_load_error = RuntimeError("配置快照仓储未装配")
            self._warn("加载配置失败", "配置快照仓储未装配")
            return False
        classification: Any = None
        try:
            document = self.configuration_snapshots.load(path)
            if not isinstance(document, dict):
                raise ValueError("配置快照根节点必须是对象")
            classification = self._classify_configuration_version(document)
            if self._classification_status(classification) == "retired":
                reason = _RETIRED_NAMED_SNAPSHOT_REASON
                self.last_load_error = ConfigurationError(reason)
                self._log(f"加载配置失败: {reason}")
                self._warn("加载配置失败", reason)
                return False
            if self._is_disk_missing_version(classification):
                reason = self._version_block_for(classification, "disk")
                if reason is None:
                    reason = str(getattr(classification, "message", ""))
                self.last_load_error = ConfigurationError(reason)
                self._log(f"加载配置失败: {reason}")
                self._warn("加载配置失败", reason)
                return False
            if (
                self._classification_status(classification) == "upgradable"
                and self._configuration_migration_preview is not None
            ):
                snapshot = self._snapshot_metadata_for_path(path)
                if snapshot is not None:
                    template_snapshot = bool(
                        getattr(snapshot, "is_template", False)
                    ) or getattr(snapshot, "metadata_path", None) is None
                    if not template_snapshot:
                        self.last_load_error = None
                        self._begin_migration_preview(
                            document,
                            ConfigurationMigrationSourceKind.SNAPSHOT,
                            {
                                "snapshot": snapshot,
                                "path": path,
                                "prepare_projection": prepare_projection,
                                "mock_name": mock_name,
                            },
                        )
                        return self._migration_pending
            if self.test_config_page is None:
                raise RuntimeError("未登记配置页，无法回填配置")
            draft = copy.deepcopy(document)
            if prepare_projection is not None:
                prepare_projection(draft)
            self.commit_draft(draft)
        except (OSError, ValueError, RuntimeError) as failure:
            self.last_load_error = failure
            self._log(f"加载配置失败: {failure}")
            self._warn("加载配置失败", str(failure))
            return False

        self._clear_migration_state()
        self.configuration_draft_origin = "disk"
        self._root_configuration_loaded = False
        self.last_version_classification = classification
        self._version_block_reason = self._version_block_for(classification, "disk")
        self.last_configuration_snapshot = None
        self.last_save_error = None
        # 草稿与页面已经回填：后续身份通知与展示刷新失败只记录，不能把“已加载”
        # 改写成失败后让调用方重试一次写盘/回填。
        if self._configuration_loaded is not None:
            self._notify_safely(
                "配置已加载，但 Mock 身份通知失败",
                lambda: self._configuration_loaded(mock_name),
            )
        self._notify_safely(
            "配置已加载，但只读状态同步失败",
            lambda: self.sync_page_read_only(self.simulation_read_only_reason()),
        )
        self._notify_safely(
            "配置已加载，但会话失效通知失败", self._notify_configuration_persisted
        )
        self._notify_safely(
            "配置已加载，但界面变更通知失败", self.notify_configuration_changed
        )
        self._log(f"已加载配置快照: {Path(path).name}")
        return True

    def is_dirty(self) -> bool:
        """两页共享草稿是否有尚未冻结为运行的修改。"""
        if self.configuration_editor is not None:
            return self.configuration_editor.is_dirty()
        checker = getattr(self.test_config_page, "is_dirty", None)
        if not callable(checker):
            return False
        return checker() is True

    def input_errors(self) -> dict[str, str]:
        """汇总两页输入错误；没有共享编辑器时返回空映射。"""
        if self.configuration_editor is None:
            return {}
        return self.configuration_editor.input_errors()


__all__ = [
    "ConfigurationEditingController",
    "MOCK_SIMULATION_READ_ONLY_REASON",
    "PowerConfigurationPagePort",
    "TestConfigurationPagePort",
]
