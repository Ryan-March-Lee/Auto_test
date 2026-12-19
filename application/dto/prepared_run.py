"""Immutable prepared-run data shared by application and presentation."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from application.ports.run_repository import RunRepositoryPort
from application.run_service import (
    RunNotResumable,
    ensure_run_repository_supports_run_contract,
    find_run_hardware_config,
    has_run_contract,
)
from domain.configuration.document import RunConfiguration
from domain.models import RunContext


@dataclass(frozen=True)
class PreparedRun:
    """Immutable data passed from configuration loading to an instrument session.

    字段语义必须保持明确：

    - ``config_path``：创建运行时的源 GUI 配置路径，仅用于兼容追踪，**不能**作为
      硬件连接或测量阶段的输入来源。
    - ``hardware_config_path``：运行目录内冻结的硬件装配配置，硬件连接与测量
      阶段必须使用它。
    - ``run_repository``：运行契约仓储；它与运行标识、运行目录和冻结快照解析入口
      一起构成运行契约（:func:`application.run_service.has_run_contract`）。
    """

    configuration: RunConfiguration
    context: RunContext
    run_directory: Path
    config_path: Path | None = None
    # 运行契约运行会携带创建它的仓储；它参与运行契约判据，缺它即不是运行契约对象。
    run_repository: RunRepositoryPort | None = None
    # 运行目录内冻结的硬件装配配置（``inputs/hardware_config.json``）。
    hardware_config_path: Path | None = None
    # 上述硬件装配配置的内容副本，供 GUI 展示运行配置；不连接硬件、不参与测量。
    hardware_config: Mapping[str, Any] | None = None

    @property
    def run_id(self) -> str:
        """Expose the prepared identity without making callers unpack context."""
        return self.context.run_id

    @property
    def has_run_contract(self) -> bool:
        """是否携带 ``runs/<run_id>/`` 运行目录契约（可用于阶段结果记录）。

        判定实现只有一份：:func:`application.run_service.has_run_contract`。它要求
        运行标识、运行目录、运行仓储与冻结快照解析入口齐备，与 GUI 边界判据
        :func:`presentation.qt.run_contract.is_valid_prepared_run` 完全一致。
        """
        return has_run_contract(self)

    @property
    def frozen_config_path(self) -> Path | None:
        """运行目录内的领域配置快照 ``config.json``；没有运行契约时为 ``None``。"""
        if not self.has_run_contract:
            return None
        return Path(self.run_directory) / "config.json"

    def hardware_connection_path(self) -> Path:
        """硬件连接与测量应使用的配置路径。

        运行契约运行固定使用运行目录内冻结的硬件配置，并在返回前确认该快照仍然
        可用：路径缺失、文件被删除或指向目录、manifest 登记项与 SHA-256 不一致时
        都抛出 :class:`RunNotResumable`。**绝不**回退到全局可变配置，避免用与本次
        运行无关的仪器地址连接硬件；不带运行契约的对象同样明确失败，而不是退回
        调用方传入的路径。
        """
        if not self.has_run_contract:
            raise RunNotResumable(
                "运行缺少运行契约（运行标识、运行目录、运行仓储与冻结快照解析入口），"
                "不能连接仪器；请重新连接仪器"
            )
        if self.hardware_config_path is None:
            raise RunNotResumable(
                f"运行 {self.run_id} 缺少有效的硬件配置快照，不能连接仪器；"
                "请重新连接仪器"
            )
        return self._verified_hardware_snapshot(Path(self.hardware_config_path))

    def _verified_hardware_snapshot(self, frozen: Path) -> Path:
        """确认契约运行的冻结硬件快照仍可用，返回可用的快照路径。

        先做文件级检查（存在、是普通文件），再要求运行契约仓储具备 manifest 校验
        能力，并以 manifest 登记项为准确认 SHA-256/大小未被篡改。任一失败都转成
        :class:`RunNotResumable`，让调用方明确失败而不是换成其它配置；仓储不完整
        同样明确失败，绝不因为缺少校验方法而放行未校验的快照。
        """
        try:
            usable = frozen.is_file()
        except OSError as error:
            raise RunNotResumable(
                f"运行 {self.run_id} 的硬件配置快照不可读: {error}"
            ) from error
        if not usable:
            raise RunNotResumable(
                f"运行 {self.run_id} 缺少有效的硬件配置快照"
                f"（{frozen} 不存在或不是普通文件）；请重新连接仪器"
            )
        repository = self.run_repository
        # 能进入本方法说明该对象被视为运行契约运行；仓储能力不完整必须明确失败，
        # 避免未做完整性校验的硬件快照被用于连接仪器。
        ensure_run_repository_supports_run_contract(repository)
        try:
            # 以 manifest 登记项为准校验：硬件快照被单独替换或删除都会在这里失败。
            return Path(find_run_hardware_config(repository, self.run_id))
        except RunNotResumable:
            raise
        except (OSError, ValueError) as error:
            raise RunNotResumable(
                f"运行 {self.run_id} 的硬件配置快照校验失败: {error}"
            ) from error
