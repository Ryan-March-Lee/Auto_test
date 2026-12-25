"""运行目录仓储服务：创建运行、读写 manifest、校验并登记文件。

本模块在 :mod:`infrastructure.persistence.run_directory` 的布局与原子读写原语之上，
提供面向运行生命周期的仓储接口：

- ``create_run``：创建唯一运行目录，写入不可变 ``config.json`` 和初始 manifest。
- ``load_manifest`` / ``update_manifest``：原子读取和更新 manifest。
- ``register_file``：按 ``inputs/`` 与 ``results/`` 目录登记文件及其 SHA-256、字节数。
- ``verify_file`` / ``verify_manifest_files``：校验登记文件是否仍与 manifest 一致。
- ``verify_artifact`` / ``verify_artifact_files``：校验 ``artifacts/`` 下已完成交付产物
  与 manifest 登记一致。
- ``discard_file`` / ``discard_run``：撤销未提交的文件或整个半成品运行目录。
- ``read_config`` / ``list_run_ids``：校验读取配置快照并枚举有效运行。

职责边界：

- 只管理运行目录内的文件，不触碰全局配置和兼容结果目录。
- 所有读写接口都要求运行已由 ``create_run`` 创建，绝不隐式新建或覆盖运行。
- 不启动测量、不访问仪器，也不在运行创建后改写 ``config.json``。
- 所有 JSON 都使用“临时文件 + 原子替换”，进程中断不会留下半截目标文件。

本实现是 ``application.ports.run_repository`` 协议端口的基础设施适配器：
应用层的 ``application.run_service.create_run_snapshot`` 与
``app.run_context.create_prepared_run`` 通过该端口创建运行快照和读取配置。
测量链路只走 ``runs/<run_id>/`` 运行目录；旧的兼容快照写入入口（``prepare_run``）已在
技术债步骤 6 删除。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import threading
import uuid
from contextlib import nullcontext, suppress
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Union

from application.ports.resume_store import ResumeStoreError
from application.ports.run_repository import (
    ManifestMutation,
    RecursiveManifestMutationError,
    RunManifestBaselineError,
    RunManifestConflictError,
    RunRepositoryLockError,
)

from domain.run.models import (
    ARTIFACT_PATH_PREFIX,
    ARTIFACT_STATUS_TRANSITIONS,
    CONFIG_FILENAME,
    INPUTS_DIRNAME,
    MANIFEST_FILENAME,
    RESULTS_DIRNAME,
    RUN_STATUS_TRANSITIONS,
    STAGE_STATUS_TRANSITIONS,
    TERMINAL_STAGE_STATUSES,
    TERMINAL_RUN_STATUSES,
    ArtifactRecord,
    ArtifactStatus,
    FileReference,
    RunManifest,
    RunStatus,
    StageStatus,
    default_manifest,
    generate_run_id,
    normalize_relative_path,
    utc_now_iso,
    validate_run_id,
)
from domain.resume.models import TASK_SCOPED_TABLES
from infrastructure.filesystem.atomic_json import publish_file_no_replace, read_json, write_json_atomic
from infrastructure.filesystem.paths import PathService
from infrastructure.persistence.json_encoder import NumpyJSONEncoder
from infrastructure.persistence.operation_log import append_event, iter_operations, new_operation_id
from infrastructure.persistence.resume_files import RESUME_STORE_FILENAME
from infrastructure.persistence.run_recovery import (
    RecoveryOperationError,
    grouped_recovery_operations,
    legacy_recovery_claims,
    pending_recovery_operations,
)
from infrastructure.persistence.run_directory import (
    RunDirectoryLayout,
    default_runs_root,
    file_reference,
    file_sha256_and_size,
    load_run_manifest,
    save_run_manifest,
)
from infrastructure.persistence.run_coordinator import (
    RunCoordinator,
    manifest_summary,
    run_lock_identity,
)
from infrastructure.persistence.resume_session_lock import (
    ResumeSessionBusyError,
    hold_session_guard,
    is_session_lock_active,
)
from infrastructure.runtime.runtime_contract import software_version_tag


PathLike = Union[str, Path]
_MUTATION_STATE = threading.local()


def _upsert(
    references: tuple[FileReference, ...], reference: FileReference
) -> tuple[FileReference, ...]:
    """按相对路径覆盖同名文件引用，保持登记顺序稳定。"""
    for index, item in enumerate(references):
        if item.path == reference.path:
            return references[:index] + (reference,) + references[index + 1 :]
    return references + (reference,)


class RunRepository:
    """在运行根目录下创建、读取和更新运行目录（Run）的仓储服务。

    默认根目录为 ``<结果根目录>/runs``，也可以通过 ``root`` 直接注入临时目录，
    便于测试和离线归档。
    """

    _MAX_ID_ATTEMPTS = 8

    def __init__(
        self,
        root: PathLike | None = None,
        *,
        paths: PathService | None = None,
        coordinator: RunCoordinator | None = None,
    ):
        if root is not None:
            self.root = Path(root).expanduser()
        else:
            self.root = default_runs_root(paths=paths)
        self._coordinator = coordinator if coordinator is not None else RunCoordinator()

    def layout(self, run_id: str) -> RunDirectoryLayout:
        """返回指定运行在运行根目录下的布局。"""
        return RunDirectoryLayout(self.root, run_id)

    def run_exists(self, run_id: str) -> bool:
        """判断运行目录是否完整存在（目录、manifest、配置快照和输入输出目录齐全）。"""
        try:
            self._require_existing_run(run_id)
        except (FileNotFoundError, ValueError):
            return False
        return True

    def create_run(
        self,
        config: Mapping[str, Any],
        *,
        run_id: str | None = None,
        software_version: str | None = None,
        notes: str | None = None,
        product_name: str | None = None,
        now: datetime | None = None,
    ) -> tuple[RunDirectoryLayout, RunManifest]:
        """创建新的运行目录，写入 ``config.json`` 和初始 manifest。

        ``config`` 是本次运行实际使用的配置快照，写入后不再被本仓储修改。
        省略 ``run_id`` 时自动生成唯一标识，并在目录名冲突时重新生成；
        显式指定的 ``run_id`` 若已存在则抛出 ``FileExistsError``，绝不覆盖。
        返回 ``(布局, 初始 manifest)``，调用方持有它作为后续阶段的运行上下文。
        """
        self._ensure_not_in_mutation(run_id or "<new-run>")
        if not isinstance(config, Mapping):
            raise ValueError("config 必须是配置映射，用于写入运行目录的 config.json")
        if run_id is not None:
            return self._create_run_coordinated(
                config,
                run_id=run_id,
                software_version=software_version,
                notes=notes,
                product_name=product_name,
                now=now,
            )
        last_error: FileExistsError | None = None
        for _ in range(self._MAX_ID_ATTEMPTS):
            try:
                return self._create_run_coordinated(
                    config,
                    run_id=generate_run_id(now=now),
                    software_version=software_version,
                    notes=notes,
                    product_name=product_name,
                    now=now,
                )
            except FileExistsError as error:
                last_error = error
        raise FileExistsError("多次生成的 run_id 都已被占用，请检查运行根目录状态") from last_error

    def load_manifest(self, run_id: str) -> RunManifest:
        """读取并校验指定运行的 manifest；运行不存在或结构不完整时直接失败。"""
        return load_run_manifest(self._require_existing_run(run_id).manifest_path)

    def update_manifest(
        self,
        run_id: str,
        manifest: RunManifest,
        *,
        now: datetime | None = None,
        baseline: RunManifest | None = None,
        operation: str = "update_manifest",
        timeout: float | None = None,
    ) -> RunManifest:
        """携带实际读取基线，在运行级协调区内比较并原子写回 manifest。

        旧整文档入口在迁移期继续可用，但不能基于旧快照静默覆盖最新提交。``baseline``
        必须显式提供实际读取的文档；省略时只允许与磁盘最新值相同的幂等写。
        """
        self._ensure_not_in_mutation(run_id)
        if not isinstance(manifest, RunManifest):
            raise TypeError("manifest 必须是 RunManifest")
        if baseline is not None and not isinstance(baseline, RunManifest):
            raise TypeError("baseline 必须是 RunManifest")
        if not isinstance(operation, str) or not operation.strip():
            raise ValueError("operation 必须是非空字符串")
        layout = self.layout(run_id)
        if manifest.run_id != layout.run_id:
            raise ValueError(
                f"manifest.run_id ({manifest.run_id}) 与目标运行目录 ({layout.run_id}) 不一致"
            )
        if baseline is not None and baseline.run_id != layout.run_id:
            raise ValueError("baseline.run_id 与目标运行目录不一致")
        self._require_existing_run(run_id)

        with self._coordinator.hold(
            self.root,
            run_id,
            operation=operation,
            timeout=timeout,
            manifest_path=layout.manifest_path,
        ):
            self._assert_not_deleted(run_id)
            self._require_existing_run(run_id)
            latest = load_run_manifest(layout.manifest_path)
            expected = baseline
            if expected is None:
                if manifest != latest:
                    summary = manifest_summary(layout.manifest_path)
                    raise RunManifestBaselineError(
                        f"运行 {run_id} 操作 {operation} 缺少显式实际读取基线，"
                        f"拒绝覆盖最新文档；最终 manifest 摘要: {summary}",
                        run_id=run_id,
                        operation=operation,
                        manifest_summary=summary,
                        commit_state="not_committed",
                    )
            elif expected != latest:
                summary = manifest_summary(layout.manifest_path)
                raise RunManifestConflictError(
                    f"运行 {run_id} 操作 {operation} 的 manifest 基线已过期，"
                    f"拒绝覆盖最新提交；最终 manifest 摘要: {summary}",
                    run_id=run_id,
                    operation=operation,
                    manifest_summary=summary,
                )
            if manifest != latest:
                self._validate_mutation_invariants(latest, manifest)
            target = manifest if now is None else replace(manifest, updated_at=utc_now_iso(now))
            save_run_manifest(layout.manifest_path, target)
            return target

    def mutate_manifest(
        self,
        run_id: str,
        mutation: ManifestMutation,
        *,
        operation: str,
        expected_status: RunStatus | None = None,
        now: datetime | None = None,
        timeout: float | None = None,
    ) -> RunManifest:
        """在协调区内重读最新 manifest，执行纯内存变更、校验并原子提交。"""
        self._ensure_not_in_mutation(run_id)
        if not callable(mutation):
            raise TypeError("mutation 必须是可调用对象")
        if not isinstance(operation, str) or not operation.strip():
            raise ValueError("operation 必须是非空字符串")
        if expected_status is not None and not isinstance(expected_status, RunStatus):
            expected_status = RunStatus(expected_status)
        layout = self.layout(run_id)
        self._require_existing_run(run_id)
        depth = getattr(_MUTATION_STATE, "depth", 0)
        _MUTATION_STATE.depth = depth + 1
        try:
            with self._coordinator.hold(
                self.root,
                run_id,
                operation=operation,
                timeout=timeout,
                manifest_path=layout.manifest_path,
            ):
                self._assert_not_deleted(run_id)
                self._require_existing_run(run_id)
                latest = self.load_manifest(run_id)
                if expected_status is not None and latest.status is not expected_status:
                    summary = manifest_summary(layout.manifest_path)
                    raise RunManifestConflictError(
                        f"运行 {run_id} 操作 {operation} 期望状态 {expected_status.value}，"
                        f"实际为 {latest.status.value}；最终 manifest 摘要: {summary}",
                        run_id=run_id,
                        operation=operation,
                        manifest_summary=summary,
                    )
                mutated = mutation(latest)
                if not isinstance(mutated, RunManifest):
                    raise TypeError("mutation 必须返回 RunManifest")
                if mutated.run_id != layout.run_id:
                    raise ValueError("mutation 不得改变 manifest.run_id")
                if (
                    mutated.created_at != latest.created_at
                    or mutated.schema_version != latest.schema_version
                    or mutated.config != latest.config
                ):
                    raise ValueError("mutation 不得改变运行身份、schema_version 或配置快照")
                self._validate_mutation_invariants(latest, mutated)
                target = replace(mutated, updated_at=utc_now_iso(now))
                save_run_manifest(layout.manifest_path, target)
                return target
        finally:
            _MUTATION_STATE.depth = depth

    def commit_stage_files(
        self,
        run_id: str,
        stage: str,
        files: Mapping[str, Any],
        *,
        result_path: str,
        description: str | None = None,
        note: str | None = None,
        now: datetime | None = None,
    ) -> FileReference:
        """按 operation_id 暂存全部阶段文件，齐备后在同一个提交区发布并完成阶段。

        目标必须尚不存在且未登记；本协议不提供覆盖入口。任何发布/登记失败都清理本次
        新文件，旧引用不受影响；manifest 替换结果不可确认时保留文件并要求人工核查。
        """
        self._ensure_not_in_mutation(run_id)
        layout = self._require_existing_run(run_id)
        if not files:
            raise ValueError("阶段文件不能为空")
        normalized: dict[str, Any] = {}
        for path, payload in files.items():
            relative = normalize_relative_path(path, field_name="阶段文件路径")
            if relative in normalized:
                raise ValueError(f"阶段文件路径重复: {relative}")
            normalized[relative] = payload
        result_path = normalize_relative_path(result_path, field_name="阶段结果路径")
        if result_path not in normalized:
            raise ValueError("主结果必须包含在阶段文件集合中")
        staged: dict[str, Path] = {}
        references: dict[str, FileReference] = {}
        published: list[str] = []
        operation_id = new_operation_id()
        identity = run_lock_identity(self.root, run_id)
        committed = False
        try:
            for relative, payload in normalized.items():
                self._classify(relative)
                target = self._resolve_reference_path(layout, relative)
                staging = target.parent / f".{target.name}.{operation_id}.tmp"
                write_json_atomic(staging, payload, encoder=NumpyJSONEncoder)
                staged[relative] = staging
                digest, size = file_sha256_and_size(staging)
                references[relative] = FileReference(
                    path=relative, sha256=digest, size_bytes=size,
                    created_at=utc_now_iso(now), stage=stage, description=description,
                )
            with self._coordinator.hold(
                self.root, run_id, operation=f"complete:{stage}", manifest_path=layout.manifest_path
            ):
                self._assert_not_deleted(run_id)
                baseline = load_run_manifest(layout.manifest_path)
                disk_baseline = baseline
                record = baseline.stage(stage)
                if record.status in TERMINAL_STAGE_STATUSES:
                    raise ValueError(
                        f"阶段 {stage} 已处于终态 {record.status.value}，不允许重新写入结果"
                    )
                if record.status is StageStatus.PENDING:
                    if baseline.status in (RunStatus.CREATED, RunStatus.INTERRUPTED):
                        baseline = baseline.with_status(RunStatus.RUNNING, now=now)
                    baseline = baseline.transition_stage(stage, StageStatus.RUNNING, now=now)
                registered_paths = {item.path for item in (*baseline.inputs, *baseline.outputs)}
                for relative in normalized:
                    target = self._resolve_reference_path(layout, relative)
                    if target.exists() or relative in registered_paths:
                        raise FileExistsError(f"阶段结果已存在，不允许覆盖: {relative}")
                append_event(
                    identity, operation_id, "stage_files_intent", run_id=run_id,
                    details={
                        "protocol": "pg01-stage-files-v1", "stage": stage,
                        "files": [
                            {"path": item.path, "sha256": item.sha256, "size_bytes": item.size_bytes}
                            for item in references.values()
                        ],
                        "result_path": result_path,
                    },
                )
                try:
                    for relative, staging in staged.items():
                        publish_file_no_replace(
                            staging, self._resolve_reference_path(layout, relative)
                        )
                        published.append(relative)
                    inputs = list(baseline.inputs)
                    outputs = list(baseline.outputs)
                    for relative, reference in references.items():
                        if self._classify(relative) == "input":
                            inputs.append(reference)
                        else:
                            outputs.append(reference)
                    updated = replace(baseline, inputs=tuple(inputs), outputs=tuple(outputs))
                    updated = updated.transition_stage(
                        stage, StageStatus.COMPLETED, result=result_path, note=note, now=now
                    )
                    self._validate_mutation_invariants(baseline, updated)
                    try:
                        save_run_manifest(layout.manifest_path, updated)
                    except OSError as error:
                        # 在同一锁内复核替换结果：未替换则回滚，已替换则收敛为
                        # committed，只有观察到第三种文档才保留为 unknown。
                        try:
                            after = load_run_manifest(layout.manifest_path)
                        except (OSError, ValueError, TypeError) as verify_error:
                            raise RunRepositoryLockError(
                                f"运行 {run_id} 阶段 {stage} 的 manifest 提交结果不确定，"
                                f"保留已发布文件供按摘要恢复: {verify_error}",
                                run_id=run_id, operation=f"complete:{stage}",
                                commit_state="unknown",
                            ) from verify_error
                        if after == updated:
                            committed = True
                        elif after != disk_baseline:
                            raise RunRepositoryLockError(
                                f"运行 {run_id} 阶段 {stage} 的 manifest 提交结果不确定，"
                                f"保留已发布文件供按摘要恢复: {error}",
                                run_id=run_id, operation=f"complete:{stage}",
                                commit_state="unknown",
                            ) from error
                        raise
                    committed = True
                except (OSError, ValueError, TypeError):
                    if not committed:
                        try:
                            for relative in reversed(published):
                                target = self._resolve_reference_path(layout, relative)
                                reference = references[relative]
                                digest, size = file_sha256_and_size(target)
                                if digest != reference.sha256 or size != reference.size_bytes:
                                    raise ValueError(f"回滚目标摘要变化，保留现场: {relative}")
                                target.unlink()
                        except (OSError, ValueError) as error:
                            raise RunRepositoryLockError(
                                f"运行 {run_id} 阶段 {stage} 回滚失败，需按摘要恢复: {error}",
                                run_id=run_id, operation=f"complete:{stage}",
                                commit_state="unknown",
                            ) from error
                    raise
                append_event(
                    identity, operation_id, "stage_files_result", run_id=run_id,
                    details={"state": "committed", "stage": stage},
                )
            return references[result_path]
        except (OSError, ValueError, TypeError) as error:
            if committed:
                raise RunRepositoryLockError(
                    f"运行 {run_id} 阶段 {stage} 已提交，但操作结果记录失败，需按摘要核查: {error}",
                    run_id=run_id, operation=f"complete:{stage}", commit_state="committed",
                ) from error
            raise
        finally:
            for staging in staged.values():
                with suppress(OSError):
                    staging.unlink(missing_ok=True)

    def register_file(
        self,
        run_id: str,
        path: PathLike,
        *,
        stage: str | None = None,
        description: str | None = None,
        now: datetime | None = None,
    ) -> FileReference:
        """登记运行目录内已完成的文件，并同步更新 manifest。

        ``path`` 可以是运行目录内的相对路径（例如 ``inputs/cable_loss.json``），
        也可以是绝对路径；文件类别由所在目录决定：``inputs/`` 记为输入，
        ``results/`` 记为输出。登记的引用包含相对路径、SHA-256、字节数和登记时间，
        重复登记同一路径会覆盖旧引用。
        """
        self._ensure_not_in_mutation(run_id)
        layout = self._require_existing_run(run_id)
        reference = file_reference(
            self._resolve_member_path(layout, path),
            layout=layout,
            stage=stage,
            description=description,
            created_at=utc_now_iso(now),
        )

        def apply(manifest: RunManifest) -> RunManifest:
            if self._classify(reference.path) == "input":
                return replace(manifest, inputs=_upsert(manifest.inputs, reference))
            return replace(manifest, outputs=_upsert(manifest.outputs, reference))

        self.mutate_manifest(run_id, apply, operation="register_file", now=now)
        return reference

    def write_run_json(
        self, run_id: str, relative_path: str, payload: Any, *, overwrite: bool = False
    ) -> str:
        """原子写入运行目录 ``inputs/`` 或 ``results/`` 下的 JSON 文件。

        只允许写在运行目录内，返回规范化后的相对路径。本方法只负责落盘，
        不修改 manifest；调用方应在文件写完后通过 :meth:`register_file` 登记校验值。
        采用临时文件加原子替换，进程中断不会留下半截目标文件。

        默认 ``overwrite=False``：目标文件已存在时抛 ``FileExistsError``，避免阶段
        提交或拆分文件写入静默覆盖已有运行结果。仅显式的重跑/覆盖流程才允许传入
        ``overwrite=True``。
        """
        self._ensure_not_in_mutation(run_id)
        layout = self._require_existing_run(run_id)
        normalized = normalize_relative_path(relative_path, field_name="运行文件路径")
        self._classify(normalized)
        target = self._resolve_reference_path(layout, normalized)
        staging = target.parent / f".{target.name}.{uuid.uuid4().hex}.tmp"
        try:
            write_json_atomic(staging, payload, encoder=NumpyJSONEncoder)
            with self._coordinator.hold(
                self.root, run_id, operation="write_run_json", manifest_path=layout.manifest_path
            ):
                self._assert_not_deleted(run_id)
                self._require_existing_run(run_id)
                if not overwrite and target.exists():
                    raise FileExistsError(f"运行文件已存在，不允许覆盖: {normalized}")
                staging.replace(target)
        finally:
            with suppress(OSError):
                staging.unlink(missing_ok=True)
        return normalized

    def discard_file(
        self,
        run_id: str,
        relative_path: str,
        *,
        only_unregistered: bool = False,
    ) -> str:
        """删除运行目录内的文件并撤销 manifest 登记。

        ``only_unregistered=True`` 用于并发补登记的失败补偿：在运行锁内重新检查，
        只要路径当前已有登记就保留文件，绝不删除其它恢复操作已复用或正在使用的文件。
        其它调用保持默认的撤销语义。
        """
        self._ensure_not_in_mutation(run_id)
        layout = self._require_existing_run(run_id)
        normalized = normalize_relative_path(relative_path, field_name="运行文件路径")
        category = self._classify(normalized)
        target = self._resolve_reference_path(layout, normalized)
        if not target.exists() and self._has_interrupted_file_discard(run_id, normalized):
            self.recover_interrupted_deletions()
            if not target.exists():
                raise FileNotFoundError(f"登记文件不存在，拒绝留下失效引用: {normalized}")
        with self._coordinator.hold(
            self.root, run_id, operation="discard_file", manifest_path=layout.manifest_path
        ):
            self._assert_not_deleted(run_id)
            baseline = load_run_manifest(layout.manifest_path)
            references = baseline.inputs if category == "input" else baseline.outputs
            reference = next((item for item in references if item.path == normalized), None)
            if only_unregistered and reference is not None:
                return normalized
            expected_digest = None
            expected_size = None
            if reference is not None and target.is_file():
                digest, size = file_sha256_and_size(target)
                if (
                    reference.sha256 is not None and digest != reference.sha256
                    or reference.size_bytes is not None and size != reference.size_bytes
                ):
                    raise ValueError(f"拒绝撤销与 manifest 登记不一致的文件: {normalized}")
            if not target.exists():
                if reference is None:
                    return normalized
                raise FileNotFoundError(f"登记文件不存在，拒绝留下失效引用: {normalized}")
            if not target.is_file() or target.is_symlink():
                raise ValueError(f"拒绝撤销非普通文件: {normalized}")
            expected_digest, expected_size = file_sha256_and_size(target)
            operation_id = new_operation_id()
            quarantine = self._quarantine_path("discards", run_id, operation_id)
            identity = run_lock_identity(self.root, run_id)
            append_event(
                identity, operation_id, "file_discard_intent", run_id=run_id,
                details={
                    "protocol": "pg01-file-discard-v2",
                    "relative_path": normalized,
                    "quarantine": str(quarantine),
                    "expected_sha256": expected_digest,
                    "expected_size_bytes": expected_size,
                },
            )
            target.replace(quarantine)
            try:
                if reference is not None:
                    remaining = tuple(item for item in references if item.path != normalized)
                    if category == "input":
                        updated = replace(baseline, inputs=remaining)
                    else:
                        updated = replace(baseline, outputs=remaining)
                    self._validate_mutation_invariants(baseline, updated)
                    save_run_manifest(layout.manifest_path, updated)
            except (OSError, ValueError, TypeError):
                try:
                    if not target.exists():
                        quarantine.replace(target)
                except OSError as restore_error:
                    append_event(
                        identity, operation_id, "file_discard_recovery_result",
                        run_id=run_id, details={"state": "unknown"},
                    )
                    raise RunRepositoryLockError(
                        f"运行 {run_id} 文件 {normalized} 已隔离但恢复失败，需人工核查",
                        run_id=run_id, operation="discard_file", commit_state="unknown",
                    ) from restore_error
                append_event(
                    identity, operation_id, "file_discard_result", run_id=run_id,
                    details={"state": "restored", "relative_path": normalized},
                )
                raise
            try:
                quarantine.unlink(missing_ok=True)
            except OSError:
                # 文件已删除且引用已撤销；隔离项遗留由显式恢复清理。
                pass
            append_event(
                identity, operation_id, "file_discard_result", run_id=run_id,
                details={"state": "committed", "relative_path": normalized},
            )
        return normalized

    def discard_run(
        self, run_id: str, *, expected_manifest: RunManifest | None = None
    ) -> str:
        """在运行级协调区内复核基线、认领并隔离撤销整个运行目录。

        ``expected_manifest`` 是调用方实际读取并用于业务判断的基线；提供时必须与
        磁盘最新文档一致。删除认领先落盘到运行根之外，随后把目录改名到同卷隔离目录。
        清理失败时保留认领和隔离目录，供显式恢复/人工处理，绝不按旧 run_id 误删新运行。
        """
        self._ensure_not_in_mutation(run_id)
        layout = self.layout(run_id)
        target = layout.run_directory
        identity = run_lock_identity(self.root, run_id)
        operation_id = new_operation_id()
        # 锁顺序：先非重入会话排他守卫（本线程/外部活动会话立即拒绝），再短存储协调锁。
        with hold_session_guard(
            self.root, run_id, timeout=0.0, operation="discard_run"
        ):
            with self._coordinator.hold(
                self.root, run_id, operation="discard_run", manifest_path=layout.manifest_path
            ):
                if (
                    target.is_symlink()
                    or (target.exists() and os.path.normcase(str(target.resolve())) != os.path.normcase(str(target)))
                ):
                    raise ValueError(f"运行目录是符号链接或联接，拒绝撤销: {run_id}")
                if not target.exists():
                    if self._has_pending_run_deletion(identity, run_id):
                        raise RunRepositoryLockError(
                            f"运行 {run_id} 存在未完成的删除认领，需先恢复或人工处理",
                            run_id=run_id,
                            operation="discard_run",
                            commit_state="unknown",
                        )
                    return layout.run_id
                if not target.is_dir():
                    raise NotADirectoryError(f"运行路径不是目录，拒绝撤销: {target}")
                latest = load_run_manifest(layout.manifest_path)
                if latest.run_id != run_id:
                    raise ValueError(f"运行目录 manifest 归属与 {run_id} 不一致，归属未知拒绝删除")
                if expected_manifest is not None:
                    if not isinstance(expected_manifest, RunManifest):
                        raise TypeError("expected_manifest 必须是 RunManifest")
                    if expected_manifest != latest:
                        raise RunManifestConflictError(
                            f"运行 {run_id} 删除基线已过期，拒绝撤销",
                            run_id=run_id,
                            operation="discard_run",
                            manifest_summary=manifest_summary(layout.manifest_path),
                        )
                if latest.status is RunStatus.RUNNING:
                    raise ValueError(f"运行 {run_id} 正在进行中，不能删除")
                manifest_bytes_before = layout.manifest_path.read_bytes()
                inventory = self._build_run_deletion_inventory(layout, latest)
                self._ensure_inventory_clean_for_discard(inventory)
                if layout.manifest_path.read_bytes() != manifest_bytes_before:
                    raise ValueError(
                        f"运行 {run_id} 清单采集期间 manifest 已变化，拒绝认领删除"
                    )
                quarantine = self._quarantine_path("runs", run_id, operation_id)
                append_event(
                    identity, operation_id, "run_delete_intent", run_id=run_id,
                    details={
                        "protocol": "pg01-run-deletion-v2",
                        "quarantine": str(quarantine),
                        "target": str(target),
                        "manifest_sha256": hashlib.sha256(
                            manifest_bytes_before
                        ).hexdigest(),
                        "inventory": inventory,
                    },
                )
                try:
                    target.replace(quarantine)
                except (OSError, ValueError, TypeError):
                    append_event(
                        identity, operation_id, "run_delete_result", run_id=run_id,
                        details={"state": "aborted"},
                    )
                    raise
                try:
                    shutil.rmtree(quarantine)
                except (OSError, ValueError, TypeError) as error:
                    try:
                        append_event(
                            identity, operation_id, "run_delete_result", run_id=run_id,
                            details={"state": "cleanup_failed", "error": str(error)},
                        )
                    except OSError as record_error:
                        raise RunRepositoryLockError(
                            f"运行 {run_id} 已认领并隔离，且失败事实记录失败；保留 {quarantine} 供人工核查",
                            run_id=run_id, operation="discard_run", commit_state="unknown",
                        ) from record_error
                    raise RunRepositoryLockError(
                        f"运行 {run_id} 已认领并隔离，但清理失败；保留 {quarantine} 供重试",
                        run_id=run_id,
                        operation="discard_run",
                        commit_state="committed",
                    )
                try:
                    append_event(
                        identity, operation_id, "run_delete_result", run_id=run_id,
                        details={"state": "committed"},
                    )
                except OSError as error:
                    raise RunRepositoryLockError(
                        f"运行 {run_id} 已删除，但结果事件记录失败，需人工核查",
                        run_id=run_id, operation="discard_run", commit_state="committed",
                    ) from error
        return layout.run_id

    def hold_storage_lock(
        self, run_id: str, *, operation: str = "storage", timeout: float | None = None
    ):
        """返回既有短存储协调锁（``runs.lock``）上下文，不新增长持锁协议。"""
        layout = self.layout(run_id)
        return self._coordinator.hold(
            self.root, run_id, operation=operation, timeout=timeout,
            manifest_path=layout.manifest_path,
        )

    def hold_session_guard(
        self, run_id: str, *, timeout: float = 0.0, operation: str = "management"
    ):
        """返回非重入会话排他守卫上下文（本线程已持租约/守卫同样立即拒绝）。"""
        return hold_session_guard(
            self.root, run_id, timeout=timeout, operation=operation
        )

    def is_session_active(self, run_id: str) -> bool:
        """非阻塞探测会话锁是否被持有（含当前线程持锁返回 True）。"""
        return is_session_lock_active(self.root, run_id)

    def _build_run_deletion_inventory(
        self, layout: RunDirectoryLayout, manifest: RunManifest
    ) -> dict[str, Any]:
        """构建运行容器删除的受审扩展清单（随 ``run_delete_intent`` 记录在同一 operation_id）。

        清单显式覆盖共置续测 SQLite 库、WAL/SHM/journal 伴随文件、冻结配置/校准
        文件与库内正文索引、所有阶段任务标识与各表行数、结果/产物、会话与尝试
        记录，以及运行目录内全部文件的字节摘要；清理仍只删除被隔离的运行目录。
        共置库读取在 ``mode=ro`` URI + ``query_only=ON`` + 显式 ``BEGIN`` 的同一
        只读事务内完成；无续测库的旧运行按 ``present=False`` 记录且不写读错标记。
        """
        run_directory = layout.run_directory
        db_path = layout.resume_store_path
        expected_run_id = manifest.run_id or layout.run_id
        if manifest.run_id != layout.run_id:
            raise ValueError(
                f"运行目录 manifest 归属与 {layout.run_id} 不一致，归属未知拒绝删除"
            )
        if db_path.is_symlink():
            raise ValueError(f"续测库路径是符号链接，归属未知拒绝删除: {db_path}")
        if db_path.exists():
            resolved_run_dir = run_directory.resolve()
            resolved_db = db_path.resolve()
            if not _is_strictly_within(resolved_run_dir, resolved_db):
                raise ValueError(f"续测库路径越出运行容器目录，拒绝删除: {db_path}")
        has_resume_store = db_path.is_file()
        store_details: dict[str, Any] = {}
        if has_resume_store:
            store_details = self._read_resume_store_inventory(
                db_path, expected_run_id=expected_run_id
            )

        # 只读查询后再扫描目录文件，确保只读访问期间生成的 -shm 等伴随文件也进入清单。
        entries: list[dict[str, Any]] = []
        for path in sorted(run_directory.rglob("*"), key=lambda item: item.as_posix()):
            relative = path.relative_to(run_directory).as_posix()
            if path.is_symlink():
                entries.append({"path": relative, "kind": "symlink"})
            elif path.is_file():
                try:
                    digest, size = file_sha256_and_size(path)
                    entries.append({
                        "path": relative,
                        "kind": "file",
                        "sha256": digest,
                        "size_bytes": size,
                    })
                except OSError as error:
                    entries.append({
                        "path": relative, "kind": "file", "error": str(error),
                    })
            elif path.is_dir():
                entries.append({"path": relative, "kind": "dir"})

        by_path = {item["path"]: item for item in entries}

        def _file_entry(path: Path) -> dict[str, Any]:
            relative = path.relative_to(run_directory).as_posix()
            record = by_path.get(relative, {})
            return {
                "relative_path": relative,
                "present": record.get("kind") == "file",
                "sha256": record.get("sha256"),
                "size_bytes": record.get("size_bytes"),
            }

        inventory: dict[str, Any] = {
            "inventory_version": 1,
            "container_run_id": layout.run_id,
            "entries": entries,
            "resume_store": _file_entry(db_path),
            "resume_companions": [
                _file_entry(path) for path in layout.resume_store_companion_paths
            ],
            "stage_task_ids": store_details.get("stage_task_ids", []),
            "stage_task_row_counts": store_details.get("stage_task_row_counts", {}),
            "frozen_documents": store_details.get("frozen_documents", []),
            "config_and_calibration_files": [],
            "result_files": [],
            "artifact_files": [],
            "session_and_attempt_records": {},
            "preserved_control_items": [
                "runs.lock",
                "sessions/",
                "operations/<non-current operation_id>",
                "deletions/<other run claim>",
            ],
        }
        for key in ("store_read_error", "ownership_error"):
            if key in store_details:
                inventory[key] = store_details[key]
        inventory["table_row_totals"] = store_details.get("table_row_totals", {})

        # 清单项来自 entries，磁盘文件集合来自独立遍历 _scan_run_regular_files，双向核对。
        listed_files = {
            item["path"] for item in inventory["entries"] if item.get("kind") == "file"
        }
        disk_files = _scan_run_regular_files(run_directory)
        missing_entries = sorted(disk_files - listed_files)
        extra_entries = sorted(listed_files - disk_files)
        if missing_entries or extra_entries:
            raise ValueError(
                "删除扩展清单与磁盘文件不一致，拒绝认领: "
                f"磁盘有而清单漏列={missing_entries}，清单多列={extra_entries}"
            )
        if has_resume_store or inventory["resume_store"]["present"] is True:
            if (
                inventory["resume_store"]["relative_path"] != RESUME_STORE_FILENAME
                or RESUME_STORE_FILENAME not in disk_files
            ):
                raise ValueError("删除扩展清单未正确覆盖续测 SQLite 主库，拒绝认领")

        file_paths = set(listed_files)
        inventory["result_files"] = sorted(
            {item.path for item in manifest.outputs if item.path}
            | {rel for rel in file_paths if rel.startswith(RESULTS_DIRNAME + "/")}
        )
        inventory["artifact_files"] = sorted(
            {item.path for item in manifest.artifacts if item.path}
            | {rel for rel in file_paths if rel.startswith(ARTIFACT_PATH_PREFIX)}
        )
        inventory["config_and_calibration_files"] = sorted(
            rel
            for rel in file_paths
            if rel == CONFIG_FILENAME or rel.startswith(INPUTS_DIRNAME + "/")
        )
        table_totals = inventory.get("table_row_totals", {})
        inventory["session_and_attempt_records"] = {
            "sqlite_tables": ["attempts", "interruptions", "recoveries"],
            "attempt_rows": table_totals.get("attempts", 0),
            "interruption_rows": table_totals.get("interruptions", 0),
            "recovery_rows": table_totals.get("recoveries", 0),
            "in_run_files": sorted(
                rel for rel in file_paths
                if "session" in rel.lower() or "attempt" in rel.lower()
            ),
        }
        return inventory

    def _read_resume_store_inventory(
        self, db_path: Path, *, expected_run_id: str
    ) -> dict[str, Any]:
        """在单个 ``mode=ro`` 读事务内采集续测库汇总；读错/归属错误写入诊断标记。"""
        details: dict[str, Any] = {}
        connection = None
        try:
            connection = sqlite3.connect(
                f"{db_path.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=0.25,
                isolation_level=None,
            )
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            quick_check = [
                tuple(row)
                for row in connection.execute("PRAGMA quick_check").fetchall()
            ]
            if quick_check != [("ok",)]:
                raise sqlite3.DatabaseError(f"quick_check 未通过: {quick_check!r}")
            existing_tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if "stage_tasks" in existing_tables:
                if self._table_has_column(connection, "stage_tasks", "run_id"):
                    owners = [
                        str(row[0])
                        for row in connection.execute(
                            "SELECT DISTINCT run_id FROM stage_tasks"
                        ).fetchall()
                    ]
                else:
                    owners = [
                        str(row[0]).split(":", 1)[0]
                        for row in connection.execute(
                            "SELECT DISTINCT stage_task_id FROM stage_tasks"
                        ).fetchall()
                    ]
                mismatched = sorted(
                    owner for owner in set(owners) if owner != expected_run_id
                )
                details["stage_task_ids"] = [
                    str(row[0])
                    for row in connection.execute(
                        "SELECT stage_task_id FROM stage_tasks ORDER BY stage_task_id"
                    ).fetchall()
                ]
                if mismatched:
                    ownership_message = (
                        f"库内 stage_tasks 归属 {mismatched} 与目标运行 {expected_run_id} 不符"
                    )
                    details["ownership_error"] = ownership_message
                    details["store_read_error"] = ownership_message
            if "frozen_documents" in existing_tables:
                details["frozen_documents"] = [
                    {
                        "stage_task_id": str(row[0]),
                        "kind": str(row[1]),
                        "sha256": str(row[2]),
                        "size_bytes": int(row[3]),
                    }
                    for row in connection.execute(
                        "SELECT stage_task_id, kind, sha256, byte_size "
                        "FROM frozen_documents ORDER BY stage_task_id, kind"
                    ).fetchall()
                ]
            row_counts: dict[str, dict[str, int]] = {}
            table_totals: dict[str, int] = {}
            for table in TASK_SCOPED_TABLES:
                if table not in existing_tables:
                    continue
                rows = connection.execute(
                    f'SELECT stage_task_id, COUNT(*) FROM "{table}" '
                    "GROUP BY stage_task_id ORDER BY stage_task_id"
                ).fetchall()
                counts = {str(row[0]): int(row[1]) for row in rows}
                total_row = connection.execute(
                    f'SELECT COUNT(*) FROM "{table}"'
                ).fetchone()
                total_count = int(total_row[0]) if total_row is not None else 0
                if sum(counts.values()) != total_count:
                    raise sqlite3.DatabaseError(
                        f"表 {table} 分组计数和与总计数 {total_count} 不一致"
                    )
                row_counts[table] = counts
                table_totals[table] = total_count
            details["stage_task_row_counts"] = row_counts
            details["table_row_totals"] = table_totals
        except (sqlite3.Error, OSError, ResumeStoreError, TypeError, KeyError, ValueError) as error:
            details["store_read_error"] = f"{type(error).__name__}: {error}"
        finally:
            if connection is not None:
                try:
                    connection.rollback()
                except sqlite3.Error:
                    pass
                try:
                    connection.close()
                except sqlite3.Error:
                    pass
        return details

    @staticmethod
    def _table_has_column(
        connection: sqlite3.Connection, table: str, column: str
    ) -> bool:
        rows = connection.execute(f'PRAGMA table_info("{table}")').fetchall()
        return any(str(row[1]) == column for row in rows)

    @staticmethod
    def _ensure_inventory_clean_for_discard(inventory: Mapping[str, Any]) -> None:
        """认领前拒清钩子：坏库/归属/`store_read_error`/计数不自洽一律抛 ``ValueError``。"""
        store_read_error = inventory.get("store_read_error")
        ownership_error = inventory.get("ownership_error")
        if store_read_error or ownership_error:
            raise ValueError(
                "续测库读取失败/归属不明，拒绝认领删除: "
                f"{store_read_error or ''} {ownership_error or ''}".strip()
            )
        stage_task_ids = list(inventory.get("stage_task_ids") or [])
        row_counts = inventory.get("stage_task_row_counts") or {}
        table_totals = inventory.get("table_row_totals")
        task_id_set = set(stage_task_ids)
        if len(task_id_set) != len(stage_task_ids):
            raise ValueError("续测库 stage_task_ids 存在重复标识，拒绝认领删除")
        if "stage_tasks" in row_counts:
            if set((row_counts.get("stage_tasks") or {}).keys()) != task_id_set:
                raise ValueError(
                    "续测库 stage_task_ids 与 stage_tasks 计数键集合不一致，拒绝认领删除"
                )
        for table, counts in row_counts.items():
            if not isinstance(counts, Mapping):
                raise ValueError(f"续测库表 {table} 计数结构无效，拒绝认领删除")
            orphan_ids = {
                str(key)
                for key, value in counts.items()
                if int(value) > 0 and str(key) not in task_id_set
            }
            if orphan_ids:
                raise ValueError(
                    f"续测库表 {table} 存在孤儿阶段引用 {sorted(orphan_ids)}，拒绝认领删除"
                )
            total = sum(int(value) for value in counts.values())
            if table_totals is not None and table in table_totals:
                if total != int(table_totals[table]):
                    raise ValueError(
                        f"续测库表 {table} 计数总和与 table_row_totals 不符，拒绝认领删除"
                    )
        session_records = inventory.get("session_and_attempt_records") or {}
        if table_totals is not None:
            for field, table in (
                ("attempt_rows", "attempts"),
                ("interruption_rows", "interruptions"),
                ("recovery_rows", "recoveries"),
            ):
                if field in session_records and table in table_totals:
                    if int(session_records[field]) != int(table_totals[table]):
                        raise ValueError(
                            f"会话/尝试汇总 {field} 与 {table} 总计数不一致，拒绝认领删除"
                        )
        resume_store = inventory.get("resume_store") or {}
        entries = inventory.get("entries") or []
        listed_files = {
            item["path"] for item in entries if item.get("kind") == "file"
        }
        if resume_store.get("present") is True:
            relative = resume_store.get("relative_path")
            if not relative or relative not in listed_files:
                raise ValueError("删除扩展清单未覆盖续测 SQLite 主库，拒绝认领")

    def publish_artifact(
        self,
        run_id: str,
        record: ArtifactRecord,
        staged_path: str,
        *,
        expected: ArtifactRecord,
        source: FileReference,
        operation: str,
        now: datetime | None = None,
    ) -> RunManifest:
        """在运行锁内复核操作身份，原子发布暂存产物并提交 completed 记录。"""
        self._ensure_not_in_mutation(run_id)
        if not isinstance(record, ArtifactRecord) or not isinstance(expected, ArtifactRecord):
            raise TypeError("产物发布必须提供 ArtifactRecord")
        if not isinstance(source, FileReference):
            raise TypeError("产物发布必须提供生成前实际读取的来源文件引用")
        if record.status is not ArtifactStatus.COMPLETED:
            raise ValueError("只能发布 completed 产物")
        if (record.kind, record.source_result) != (expected.kind, expected.source_result):
            raise ValueError("产物发布的操作身份与生成前记录不一致")
        if not isinstance(operation, str) or not operation.strip():
            raise ValueError("operation 必须是非空字符串")
        layout = self._require_existing_run(run_id)
        staged = self._resolve_artifact_path(layout, staged_path)
        final = self._resolve_artifact_path(layout, str(record.path))
        if staged == final or not staged.name.endswith(".tmp"):
            raise ValueError("产物暂存路径必须是 artifacts/ 下独立的 .tmp 文件")
        if (file_sha256_and_size(staged) != (record.sha256, record.size_bytes)):
            raise ValueError("产物暂存文件与待登记摘要/大小不一致")
        staged_stat = staged.stat()

        with self._coordinator.hold(
            self.root, run_id, operation=operation, timeout=None,
            manifest_path=layout.manifest_path,
        ):
            self._assert_not_deleted(run_id)
            self._require_existing_run(run_id)
            latest = load_run_manifest(layout.manifest_path)
            registered_source = next(
                (
                    item for item in (*latest.inputs, *latest.outputs)
                    if item.path == source.path
                ),
                None,
            )
            if registered_source != source:
                raise RunManifestConflictError(
                    f"运行 {run_id} 操作 {operation} 的来源文件引用已改变，拒绝发布产物",
                    run_id=run_id, operation=operation,
                    manifest_summary=manifest_summary(layout.manifest_path),
                )
            try:
                # 引用未变不代表正文未变；发布前按登记摘要重新核验实际来源。
                self.verify_file(run_id, source)
            except (OSError, ValueError) as error:
                raise RunManifestConflictError(
                    f"运行 {run_id} 操作 {operation} 的来源文件内容已改变，拒绝发布产物: {error}",
                    run_id=run_id, operation=operation,
                    manifest_summary=manifest_summary(layout.manifest_path),
                ) from error
            sources = [
                name for name, item in latest.stages.items()
                if item.status is StageStatus.COMPLETED and item.result == record.source_result
            ]
            if len(sources) != 1:
                raise RunManifestConflictError(
                    f"运行 {run_id} 操作 {operation} 的来源阶段状态已改变，拒绝发布产物",
                    run_id=run_id, operation=operation,
                    manifest_summary=manifest_summary(layout.manifest_path),
                )
            current = latest.find_artifact(record.kind, source_result=record.source_result)
            if current == record and expected.status is not ArtifactStatus.COMPLETED:
                self.verify_artifact(run_id, record)
                return latest
            if current != expected:
                raise RunManifestConflictError(
                    f"运行 {run_id} 操作 {operation} 的产物操作身份已过期，拒绝覆盖",
                    run_id=run_id, operation=operation,
                    manifest_summary=manifest_summary(layout.manifest_path),
                )
            if expected.status is ArtifactStatus.COMPLETED and expected != record:
                raise RunManifestConflictError(
                    f"运行 {run_id} 操作 {operation} 试图改变已完成产物",
                    run_id=run_id, operation=operation,
                    manifest_summary=manifest_summary(layout.manifest_path),
                )
            current_stat = staged.stat()
            if (
                current_stat.st_size != staged_stat.st_size
                or current_stat.st_mtime_ns != staged_stat.st_mtime_ns
                or current_stat.st_ino != staged_stat.st_ino
            ):
                raise ValueError("产物暂存文件在发布前被改变")
            # 所有纯内存状态/不变量校验必须先于文件替换；校验失败不得留下正式路径副作用。
            target = latest.with_artifact(record, now=now)
            target = replace(target, updated_at=utc_now_iso(now))
            self._validate_mutation_invariants(latest, target)
            os.replace(staged, final)
            try:
                save_run_manifest(layout.manifest_path, target)
            except OSError as error:
                raise RunRepositoryLockError(
                    f"运行 {run_id} 操作 {operation} 的产物已发布到 {record.path}，"
                    f"但 manifest 提交失败，需按摘要核查: {error}",
                    run_id=run_id, operation=operation,
                    manifest_summary=manifest_summary(layout.manifest_path),
                    commit_state="unknown",
                ) from error
            return target

    def recover_stage_result(
        self,
        run_id: str,
        stage: str,
        result_path: str,
        *,
        required_paths: tuple[str, ...],
        failure: str,
        now: datetime | None = None,
    ) -> RunManifest:
        """只补正式结果记账；失败终态必须与原始记账错误完全匹配才可恢复。"""
        self._ensure_not_in_mutation(run_id)
        if not isinstance(failure, str) or not failure.strip():
            raise ValueError("补登记必须提供原始记账失败文本")
        layout = self._require_existing_run(run_id)
        with self._coordinator.hold(
            self.root, run_id, operation=f"recover-result:{stage}",
            timeout=None, manifest_path=layout.manifest_path,
        ):
            self._assert_not_deleted(run_id)
            self._require_existing_run(run_id)
            latest = load_run_manifest(layout.manifest_path)
            record = latest.stage(stage)
            registered = {item.path for item in (*latest.inputs, *latest.outputs)}
            if any(path not in registered for path in (result_path, *required_paths)):
                raise ValueError(f"阶段 {stage} 的补登记文件尚未全部登记")
            if record.status is StageStatus.COMPLETED:
                if record.result != result_path:
                    raise RunManifestConflictError(
                        f"运行 {run_id} 阶段 {stage} 已登记不同结果，拒绝补登记",
                        run_id=run_id, operation=f"recover-result:{stage}",
                        manifest_summary=manifest_summary(layout.manifest_path),
                    )
                return latest
            if record.status in TERMINAL_STAGE_STATUSES:
                if not (
                    record.status is StageStatus.FAILED
                    and record.error == failure
                    and latest.status is RunStatus.FAILED
                ):
                    raise ValueError(
                        f"阶段 {stage} 的终态不是本次记账失败，拒绝恢复"
                    )
            if latest.status in TERMINAL_RUN_STATUSES and not (
                latest.status is RunStatus.FAILED
                and record.status is StageStatus.FAILED
                and record.error == failure
            ):
                raise ValueError(f"运行 {run_id} 已处于终态，拒绝补登记")

            def recover(current: RunManifest) -> RunManifest:
                if current.stage(stage).status is StageStatus.PENDING:
                    current = current.with_status(RunStatus.RUNNING, now=now)
                    current = current.transition_stage(stage, StageStatus.RUNNING, now=now)
                return current.transition_stage(
                    stage, StageStatus.COMPLETED, result=result_path, now=now
                )

            if record.status is StageStatus.FAILED:
                recovered = recover(
                    replace(
                        latest,
                        status=RunStatus.RUNNING,
                        error=None,
                        stages={
                            **latest.stages,
                            stage: replace(record, status=StageStatus.RUNNING, error=None),
                        },
                    )
                )
                self._validate_mutation_invariants(
                    latest, recovered, recovered_stage=stage
                )
                target = replace(recovered, updated_at=utc_now_iso(now))
            else:
                target = recover(latest)
                target = replace(target, updated_at=utc_now_iso(now))
                self._validate_mutation_invariants(latest, target)
            save_run_manifest(layout.manifest_path, target)
            return target

    def read_config(self, run_id: str, *, verify: bool = True) -> Any:
        """读取运行目录中的配置快照 ``config.json``。

        默认按 manifest 登记的 SHA-256 和大小校验文件，发现被替换时拒绝返回；
        仅在确实需要读取历史或损坏快照时才显式传 ``verify=False``。
        """
        layout = self._require_existing_run(run_id)
        if verify:
            manifest = load_run_manifest(layout.manifest_path)
            if manifest.config is None:
                raise ValueError(f"manifest 未登记配置快照: {run_id}")
            if manifest.config.path != CONFIG_FILENAME:
                raise ValueError(f"manifest 配置快照路径异常: {manifest.config.path!r}")
            self.verify_file(run_id, manifest.config)
        return read_json(layout.config_path)

    def read_run_json(
        self, run_id: str, relative_path: str, *, verify: bool = True
    ) -> Any:
        """按 manifest 登记的校验值读取运行目录内的 JSON 文件。

        默认要求目标文件已被 manifest 登记，且 SHA-256 与大小与登记项一致，否则
        拒绝返回，避免上层把被替换或漏登记的文件当作有效快照。调用方按各自语义
        校验内容（例如领域配置快照或硬件装配快照使用不同 schema）。
        """
        layout = self._require_existing_run(run_id)
        normalized = normalize_relative_path(relative_path, field_name="运行文件路径")
        category = self._classify(normalized)
        if verify:
            manifest = load_run_manifest(layout.manifest_path)
            references = manifest.inputs if category == "input" else manifest.outputs
            reference = next(
                (item for item in references if item.path == normalized), None
            )
            if reference is None:
                raise ValueError(f"manifest 未登记运行文件: {normalized}")
            target = self._resolve_reference_path(layout, normalized)
            if not target.is_file():
                raise FileNotFoundError(f"登记文件不存在或不是普通文件: {normalized}")
            # 校验与解析必须消费同一次读取的字节；先校验路径再重新打开文件会留下
            # 快照被替换的窗口，使实际装配内容与 manifest 证明的内容不一致。
            payload = target.read_bytes()
            if reference.sha256 is not None and hashlib.sha256(payload).hexdigest() != reference.sha256:
                raise ValueError(f"文件 SHA-256 与 manifest 不一致: {normalized}")
            if reference.size_bytes is not None and len(payload) != reference.size_bytes:
                raise ValueError(f"文件大小与 manifest 不一致: {normalized}")
            return json.loads(payload.decode("utf-8"))
        target = self._resolve_reference_path(layout, normalized)
        return read_json(target)

    def verify_file(self, run_id: str, reference: FileReference) -> Path:
        """校验登记文件仍位于运行目录内，且 SHA-256 和大小与引用一致。"""
        if not isinstance(reference, FileReference):
            raise TypeError("reference 必须是 FileReference")
        layout = self._require_existing_run(run_id)
        path = self._resolve_reference_path(layout, reference.path)
        if not path.is_file():
            raise FileNotFoundError(f"登记文件不存在或不是普通文件: {reference.path}")
        digest, size = file_sha256_and_size(path)
        if reference.sha256 is not None and digest != reference.sha256:
            raise ValueError(f"文件 SHA-256 与 manifest 不一致: {reference.path}")
        if reference.size_bytes is not None and size != reference.size_bytes:
            raise ValueError(f"文件大小与 manifest 不一致: {reference.path}")
        return path

    def verify_manifest_files(
        self,
        run_id: str,
        *,
        verify_config: bool = True,
        verify_inputs: bool = True,
        verify_outputs: bool = True,
    ) -> RunManifest:
        """校验 manifest 登记的全部或部分文件引用，返回读取到的 manifest。"""
        manifest = self.load_manifest(run_id)
        references: list[FileReference] = []
        if verify_config and manifest.config is not None:
            references.append(manifest.config)
        if verify_inputs:
            references.extend(manifest.inputs)
        if verify_outputs:
            references.extend(manifest.outputs)
        for reference in references:
            self.verify_file(run_id, reference)
        return manifest

    def verify_artifact(self, run_id: str, artifact: ArtifactRecord) -> Path:
        """校验单条已登记交付产物仍存在且与 manifest 登记值一致。

        只有 ``completed`` 产物才有文件可校验。文件缺失、路径越界（含 ``artifacts/``
        被替换成指向别处的符号链接）、大小或 SHA-256 不一致都直接失败，使“产物已生成”
        不能只靠 manifest 的一句声明成立；调用方据此拒绝复用被损坏的产物。
        """
        if not isinstance(artifact, ArtifactRecord):
            raise TypeError("artifact 必须是 ArtifactRecord")
        if artifact.status is not ArtifactStatus.COMPLETED:
            raise ValueError(
                f"只有 completed 产物有可校验文件，实际: {artifact.status.value}"
            )
        if artifact.path is None:
            raise ValueError("completed 产物必须登记路径")
        layout = self._require_existing_run(run_id)
        path = self._resolve_artifact_path(layout, artifact.path)
        if not path.is_file():
            raise FileNotFoundError(
                f"登记产物不存在或不是普通文件: {artifact.path}"
            )
        digest, size = file_sha256_and_size(path)
        if artifact.sha256 is not None and digest != artifact.sha256:
            raise ValueError(f"产物 SHA-256 与 manifest 不一致: {artifact.path}")
        if artifact.size_bytes is not None and size != artifact.size_bytes:
            raise ValueError(f"产物大小与 manifest 不一致: {artifact.path}")
        return path

    def verify_artifact_files(self, run_id: str) -> RunManifest:
        """校验 manifest 登记的全部交付产物文件仍存在且与登记值一致。

        只校验 ``completed`` 产物：``pending`` 尚未生成，``failed`` 按契约不登记路径，
        ``not_applicable`` 本来就没有文件。逐条委托 :meth:`verify_artifact`，因此缺失、
        越界或校验值不一致的产物都会被独立发现。
        """
        manifest = self.load_manifest(run_id)
        for record in manifest.artifacts:
            if record.status is not ArtifactStatus.COMPLETED:
                continue
            self.verify_artifact(run_id, record)
        return manifest

    def list_run_ids(self, *, include_invalid: bool = False) -> tuple[str, ...]:
        """按名称排序列出运行根目录下的运行标识。

        默认只返回名称合法、包含可解析 manifest 且 ``manifest.run_id`` 与目录名一致的运行；
        ``include_invalid=True`` 时额外返回名称合法但 manifest 缺失或损坏的目录，便于诊断。
        """
        if not self.root.is_dir():
            return ()
        run_ids: list[str] = []
        for item in sorted(self.root.iterdir(), key=lambda path: path.name):
            if not item.is_dir():
                continue
            try:
                validate_run_id(item.name)
            except ValueError:
                continue
            if include_invalid or self._is_valid_run(item):
                run_ids.append(item.name)
        return tuple(run_ids)

    def _require_existing_run(self, run_id: str) -> RunDirectoryLayout:
        """确认运行完整存在，返回其布局；缺失时抛出 ``FileNotFoundError``。"""
        layout = self.layout(run_id)
        if not layout.run_directory.is_dir():
            raise FileNotFoundError(f"运行不存在: {run_id}")
        missing = [
            name
            for name, path in (
                (MANIFEST_FILENAME, layout.manifest_path),
                (CONFIG_FILENAME, layout.config_path),
            )
            if not path.is_file()
        ]
        if not layout.inputs_dir.is_dir():
            missing.append(INPUTS_DIRNAME + "/")
        if not layout.results_dir.is_dir():
            missing.append(RESULTS_DIRNAME + "/")
        if missing:
            raise FileNotFoundError(
                f"运行目录结构不完整 {run_id}: 缺少 " + ", ".join(missing)
            )
        return layout

    def _is_valid_run(self, run_directory: Path) -> bool:
        """判断目录是否是一个 manifest 可解析且标识一致的运行。"""
        try:
            manifest = load_run_manifest(run_directory / MANIFEST_FILENAME)
        except (OSError, ValueError):
            return False
        return manifest.run_id == run_directory.name

    @staticmethod
    def _resolve_member_path(layout: RunDirectoryLayout, path: PathLike) -> Path:
        """把运行目录内的相对路径解析为绝对路径；绝对路径保持原样。"""
        candidate = Path(path)
        return candidate if candidate.is_absolute() else layout.run_directory / candidate

    def _resolve_reference_path(self, layout: RunDirectoryLayout, relative_path: str) -> Path:
        """把 manifest 相对路径解析到运行目录内，并拒绝越界引用。"""
        path = layout.run_directory / Path(*relative_path.split("/"))
        layout.relative_path(path)
        return path

    def _resolve_artifact_path(
        self, layout: RunDirectoryLayout, relative_path: str
    ) -> Path:
        """把 manifest 登记的产物路径解析到 ``artifacts/`` 内，并拒绝越界引用。

        只校验“运行目录内”还不够：``artifacts/`` 被替换成指向运行目录其它位置或目录外
        的符号链接时，同一个相对路径会解析到别的地方。因此这里按真实路径（含符号链接）
        重新计算相对路径，并要求它仍然以 ``artifacts/`` 开头。
        """
        path = self._resolve_reference_path(layout, relative_path)
        resolved_relative = layout.relative_path(path)
        if not resolved_relative.startswith(ARTIFACT_PATH_PREFIX):
            raise ValueError(
                f"产物路径解析后不在 {ARTIFACT_PATH_PREFIX} 下: {relative_path}"
            )
        return layout.run_directory / Path(*resolved_relative.split("/"))

    def _create_run_coordinated(
        self,
        config: Mapping[str, Any],
        *,
        run_id: str,
        software_version: str | None,
        notes: str | None,
        product_name: str | None,
        now: datetime | None,
    ) -> tuple[RunDirectoryLayout, RunManifest]:
        layout = self.layout(run_id)
        with self._coordinator.hold(
            self.root, run_id, operation="create_run", manifest_path=layout.manifest_path
        ):
            self._assert_not_deleted(run_id)
            return self._create_run(
                config,
                run_id=run_id,
                software_version=software_version,
                notes=notes,
                product_name=product_name,
                now=now,
            )

    def _create_run(
        self,
        config: Mapping[str, Any],
        *,
        run_id: str,
        software_version: str | None,
        notes: str | None,
        product_name: str | None,
        now: datetime | None,
    ) -> tuple[RunDirectoryLayout, RunManifest]:
        layout = self.layout(run_id)
        try:
            # mkdir 成功才代表本调用拥有该运行目录，避免并发时误删他人目录。
            layout.run_directory.mkdir(parents=True, exist_ok=False)
        except FileExistsError as error:
            raise FileExistsError(f"运行目录已存在，不允许覆盖: {layout.run_directory}") from error
        try:
            layout.inputs_dir.mkdir(exist_ok=True)
            layout.results_dir.mkdir(exist_ok=True)
            layout.artifacts_dir.mkdir(exist_ok=True)
            write_json_atomic(layout.config_path, config, encoder=NumpyJSONEncoder)
            config_reference = file_reference(
                layout.config_path, layout=layout, description="运行配置快照"
            )
            manifest = default_manifest(
                layout.run_id,
                now=now,
                software_version=software_version or software_version_tag(),
                config=config_reference,
            )
            if notes is not None or product_name is not None:
                manifest = replace(manifest, notes=notes, product_name=product_name)
            save_run_manifest(layout.manifest_path, manifest)
        except Exception:
            # 半途失败时清理本调用创建的目录，避免留下看似可用的运行。
            shutil.rmtree(layout.run_directory, ignore_errors=True)
            raise
        return layout, manifest

    def recover_interrupted_deletions(self) -> tuple[str, ...]:
        """显式续清已认领隔离项；重放复核身份与摘要，不触碰后来登记的文件。

        先按非重入非阻塞方式取得目标运行的会话排他守卫，再在守卫内使用短存储锁：
        本线程、其它线程或进程已有活动会话持有会话锁的认领/隔离项跳过且不写事件，
        保持原现场不动；释放锁后同一 ``operation_id`` 可正常续清。
        """
        identity = run_lock_identity(self.root, "recovery")
        recovered: list[str] = []
        operations = grouped_recovery_operations(identity)
        pending_ids = {
            item["operation_id"]
            for item in pending_recovery_operations(identity, operations=operations)
        }
        for operation_id, operation in operations.items():
            # 已收敛的历史操作只校验事件结构，不读取可能已删除的运行 manifest。
            if operation_id not in pending_ids:
                continue
            intent = operation["intent"]
            target_run_id = intent["run_id"]
            session_guard = (
                hold_session_guard(
                    self.root, target_run_id, timeout=0.0,
                    operation="recover_interrupted_deletions",
                )
                if isinstance(target_run_id, str) and target_run_id
                else nullcontext()
            )
            try:
                with session_guard:
                    changed = self._replay_operation(
                        identity, operation_id, intent,
                        [operation["result"]] if operation["result"] else [],
                        self.layout(target_run_id),
                    )
            except ResumeSessionBusyError:
                # 活动会话仍持有排他租约：保留认领、隔离目录与事件，不纳入本次自动恢复。
                continue
            except ValueError as error:
                if isinstance(error, RecoveryOperationError):
                    raise
                raise RecoveryOperationError(operation_id, f"续清失败，需人工核查: {error}") from error
            if changed:
                recovered.append(operation_id)
        # 旧版认领仍可读取；只处理隔离位置，不按旧 run_id 删除目录。
        for claim in legacy_recovery_claims(identity):
            try:
                with hold_session_guard(
                    self.root, claim["run_id"], timeout=0.0,
                    operation="recover_legacy_claim",
                ):
                    self._recover_legacy_claim(identity, claim)
            except ResumeSessionBusyError:
                continue
            except ValueError as error:
                if isinstance(error, RecoveryOperationError):
                    raise
                raise RecoveryOperationError(
                    claim["operation_id"], f"续清失败，需人工核查: {error}"
                ) from error
            recovered.append(claim["operation_id"])
        return tuple(recovered)

    def _replay_operation(
        self,
        identity,
        operation_id: str,
        intent: dict[str, Any],
        results: list[dict[str, Any]],
        layout: RunDirectoryLayout,
    ) -> bool:
        with self._coordinator.hold(
            self.root, layout.run_id, operation="recover-deletion",
            manifest_path=layout.manifest_path,
        ):
            return self._replay_operation_locked(
                identity, operation_id, intent, results, layout
            )

    def _replay_operation_locked(
        self,
        identity,
        operation_id: str,
        intent: dict[str, Any],
        results: list[dict[str, Any]],
        layout: RunDirectoryLayout,
    ) -> bool:
        event = intent["event"]
        facts = intent.get("details", {})
        expected_protocol = {
            "run_delete_intent": "pg01-run-deletion-v2",
            "file_discard_intent": "pg01-file-discard-v2",
            "stage_files_intent": "pg01-stage-files-v1",
        }[event]
        if facts.get("protocol") != expected_protocol:
            raise ValueError(f"操作 {operation_id} 协议不匹配，需人工核查")
        if event == "stage_files_intent":
            changed = False
            latest = load_run_manifest(layout.manifest_path)
            record = latest.stage(facts["stage"])
            files = facts.get("files")
            if not isinstance(files, list) or not files:
                raise ValueError(f"操作 {operation_id} 文件事实无效，需人工核查")
            expected = {item["path"]: item for item in files}
            if len(expected) != len(files) or (
                record.status is StageStatus.COMPLETED
                and record.result != facts.get("result_path")
            ):
                raise ValueError(f"操作 {operation_id} 文件身份冲突，需人工核查")
            actual = {
                item.path: item for item in (*latest.inputs, *latest.outputs)
                if item.path in expected
            }
            if record.status is StageStatus.COMPLETED:
                if set(actual) != set(expected) or any(
                    actual[path].sha256 != item["sha256"]
                    or actual[path].size_bytes != item["size_bytes"]
                    for path, item in expected.items()
                ):
                    raise ValueError(f"操作 {operation_id} 与已完成阶段不一致，需人工核查")
                for path, item in expected.items():
                    target = self._resolve_reference_path(layout, path)
                    digest, size = file_sha256_and_size(target)
                    if digest != item["sha256"] or size != item["size_bytes"]:
                        raise ValueError(f"操作 {operation_id} 已完成文件摘要变化，需人工核查")
                if results and results[0]["details"].get("state") == "committed":
                    return False
            else:
                for item in files:
                    target = self._resolve_reference_path(layout, item["path"])
                    if item["path"] in actual:
                        raise ValueError(f"操作 {operation_id} 文件已被其它操作登记，需人工核查")
                    if target.exists():
                        digest, size = file_sha256_and_size(target)
                        if digest != item["sha256"] or size != item["size_bytes"]:
                            raise ValueError(f"操作 {operation_id} 发布文件摘要变化，需人工核查")
                        target.unlink()
                        changed = True
            append_event(
                identity, operation_id, "stage_files_recovery_result", run_id=layout.run_id,
                details={"state": "committed" if record.status is StageStatus.COMPLETED else "restored"},
            )
            return True
        state = results[0]["details"].get("state") if results else None
        category = "runs" if event == "run_delete_intent" else "discards"
        run_identity = run_lock_identity(self.root, layout.run_id)
        expected_quarantine = (
            identity.control_directory / category / f"{run_identity.digest}-{operation_id}"
        )
        quarantine = Path(facts.get("quarantine", ""))
        if quarantine != expected_quarantine:
            raise ValueError(f"操作 {operation_id} 隔离路径越界，需人工核查")
        _ensure_quarantine_safe(quarantine)
        target = (
            layout.run_directory if event == "run_delete_intent"
            else self._resolve_reference_path(layout, facts.get("relative_path", ""))
        )
        if target.is_symlink() or (target.exists() and os.path.normcase(str(target.resolve())) != os.path.normcase(str(target))):
            raise ValueError(f"操作 {operation_id} 原位置是链接或联接，需人工核查")
        if state == "committed":
            if event == "run_delete_intent":
                if quarantine.exists():
                    self._verify_run_delete_claim_for_cleanup(
                        operation_id, facts
                    )
                    self._verify_quarantined_run(operation_id, quarantine, facts)
                    self._verify_quarantined_store_for_cleanup(
                        operation_id, quarantine, facts, layout.run_id
                    )
                    shutil.rmtree(quarantine)
                    return True
                return False
            if not quarantine.exists():
                return False
            self._verify_quarantined_file(operation_id, quarantine, facts)
            quarantine.unlink()
            return True
        if state == "restored":
            if target.is_file() and not quarantine.exists():
                return False
            raise ValueError(f"操作 {operation_id} 恢复事实不完整，需人工核查")
        if state == "aborted":
            if not quarantine.exists():
                return False
            raise ValueError(f"操作 {operation_id} 中止后仍有隔离项，需人工核查")
        if state not in (None, "cleanup_failed"):
            raise ValueError(f"操作 {operation_id} 结果状态无效，需人工核查")

        if event == "run_delete_intent":
            if target.exists() and quarantine.exists():
                raise ValueError(f"操作 {operation_id} 原目录与隔离目录同时存在，需人工核查")
            if target.exists():
                digest = hashlib.sha256(layout.manifest_path.read_bytes()).hexdigest()
                if digest != facts.get("manifest_sha256"):
                    raise ValueError(f"操作 {operation_id} 中止后 manifest 已变化，需人工核查")
                recovered_state = "aborted"
            elif quarantine.exists():
                self._verify_run_delete_claim_for_cleanup(
                    operation_id, facts
                )
                self._verify_quarantined_run(operation_id, quarantine, facts)
                self._verify_quarantined_store_for_cleanup(
                    operation_id, quarantine, facts, layout.run_id
                )
                shutil.rmtree(quarantine)
                append_event(
                    identity, operation_id, "run_delete_recovery_result", run_id=layout.run_id,
                    details={"state": "committed"},
                )
                return True
            else:
                return self._record_unknown_recovery(
                    identity, operation_id, layout.run_id,
                    "run_delete_recovery_result",
                )
        else:
            if target.exists() and quarantine.exists():
                # 中断后原位置出现后来文件：核验隔离副本后只清理副本，保护后来文件。
                self._verify_quarantined_file(operation_id, quarantine, facts)
                quarantine.unlink()
                append_event(
                    identity, operation_id, "file_discard_recovery_result", run_id=layout.run_id,
                    details={"state": "committed"},
                )
                return True
            if target.exists():
                recovered_state = "restored"
            elif not layout.run_directory.exists():
                if quarantine.exists():
                    quarantine.unlink()
                    append_event(
                        identity, operation_id, "file_discard_recovery_result", run_id=layout.run_id,
                        details={"state": "committed"},
                    )
                    return True
                return self._record_unknown_recovery(
                    identity, operation_id, layout.run_id,
                    "file_discard_recovery_result",
                )
            elif quarantine.exists():
                self._verify_quarantined_file(operation_id, quarantine, facts)
                latest = load_run_manifest(layout.manifest_path)
                reference = next(
                    (item for item in (*latest.inputs, *latest.outputs) if item.path == facts["relative_path"]),
                    None,
                )
                if reference is not None:
                    if reference.sha256 != facts.get("expected_sha256") or reference.size_bytes != facts.get("expected_size_bytes"):
                        raise ValueError(f"操作 {operation_id} 与当前登记不一致，需人工核查")
                    quarantine.replace(target)
                    recovered_state = "restored"
                else:
                    quarantine.unlink()
                    append_event(
                        identity, operation_id, "file_discard_recovery_result", run_id=layout.run_id,
                        details={"state": "committed"},
                    )
                    return True
            else:
                latest = load_run_manifest(layout.manifest_path)
                reference = next(
                    (item for item in (*latest.inputs, *latest.outputs) if item.path == facts["relative_path"]),
                    None,
                )
                if reference is not None:
                    return self._record_unknown_recovery(
                        identity, operation_id, layout.run_id,
                        "file_discard_recovery_result",
                    )
                recovered_state = "committed"
        append_event(
            identity, operation_id,
            "run_delete_recovery_result" if event == "run_delete_intent" else "file_discard_recovery_result",
            run_id=layout.run_id, details={"state": recovered_state},
        )
        return True

    @staticmethod
    def _verify_quarantined_file(operation_id: str, quarantine: Path, facts: Mapping[str, Any]) -> None:
        if not quarantine.is_file():
            raise ValueError(f"操作 {operation_id} 隔离项不是普通文件，需人工核查")
        digest, size = file_sha256_and_size(quarantine)
        if digest != facts.get("expected_sha256") or size != facts.get("expected_size_bytes"):
            raise ValueError(f"操作 {operation_id} 隔离文件摘要变化，需人工核查")

    @staticmethod
    def _verify_quarantined_run(operation_id: str, quarantine: Path, facts: Mapping[str, Any]) -> None:
        """续清隔离运行目录前复核隔离目录归属，绝不按同名 ``run_id`` 盲删内容。

        若隔离目录内 ``manifest.json`` 已被部分清理删除，允许重试继续完成剩余清理；
        只要 ``manifest.json`` 仍存在，就必须与认领时的 ``manifest_sha256`` 完全一致。
        """
        _ensure_quarantine_safe(quarantine)
        if not quarantine.is_dir():
            raise ValueError(f"操作 {operation_id} 隔离项不是普通目录，需人工核查")
        expected_digest = facts.get("manifest_sha256")
        manifest_path = quarantine / MANIFEST_FILENAME
        if manifest_path.is_symlink():
            raise ValueError(f"操作 {operation_id} 隔离 manifest 是链接，需人工核查")
        if manifest_path.exists():
            if not isinstance(expected_digest, str) or not expected_digest:
                raise ValueError(f"操作 {operation_id} 缺少 manifest 摘要，需人工核查")
            actual_digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            if actual_digest != expected_digest:
                raise ValueError(f"操作 {operation_id} 隔离目录 manifest 归属摘要不符，需人工核查")

    @staticmethod
    def _verify_run_delete_claim_for_cleanup(
        operation_id: str, facts: Mapping[str, Any]
    ) -> None:
        """隔离清理前拒绝携带 ``store_read_error``/``ownership_error`` 标记的认领。"""
        sources: list[Mapping[str, Any]] = [facts]
        inventory = facts.get("inventory")
        if isinstance(inventory, Mapping):
            sources.append(inventory)
        for source in sources:
            for key in ("store_read_error", "ownership_error"):
                value = source.get(key)
                if value:
                    raise ValueError(
                        f"操作 {operation_id} 认领含续测库读取/归属错误（{key}={value}），需人工核查"
                    )

    @staticmethod
    def _verify_quarantined_store_for_cleanup(
        operation_id: str,
        quarantine: Path,
        facts: Mapping[str, Any],
        run_id: str,
    ) -> None:
        """隔离清理前核验仍在隔离目录且 ``manifest.json`` 已核验的续测库可读与归属。

        若 ``manifest.json`` 或续测主库已被先前部分清理删除而不存在，则跳过本项重开
        核验，按既有协议完成剩余清理；绝不修改或 checkpoint 被读取的库文件。
        """
        manifest_path = quarantine / MANIFEST_FILENAME
        if not manifest_path.exists():
            return
        inventory = facts.get("inventory")
        relative_value: Any = None
        if isinstance(inventory, Mapping):
            resume_store = inventory.get("resume_store")
            if isinstance(resume_store, Mapping):
                relative_value = resume_store.get("relative_path")
        relative_text = (
            relative_value
            if isinstance(relative_value, str) and relative_value.strip()
            else "resume.sqlite3"
        )
        try:
            relative = normalize_relative_path(
                relative_text, field_name="续测库相对路径"
            )
        except ValueError as error:
            raise ValueError(
                f"操作 {operation_id} 认领续测库路径非法，需人工核查: {error}"
            ) from error
        store_path = quarantine / Path(relative)
        if store_path.is_symlink() or (
            store_path.exists()
            and os.path.normcase(str(store_path.resolve()))
            != os.path.normcase(str(store_path))
        ):
            raise ValueError(
                f"操作 {operation_id} 隔离续测库是链接或越界路径，需人工核查"
            )
        resolved_store = store_path.resolve()
        if not _is_strictly_within(quarantine.resolve(), resolved_store):
            raise ValueError(
                f"操作 {operation_id} 隔离续测库越出隔离目录，需人工核查"
            )
        connection = None
        try:
            if not store_path.is_file():
                return
            connection = sqlite3.connect(
                f"{resolved_store.as_uri()}?mode=ro",
                uri=True,
                timeout=0.25,
                isolation_level=None,
            )
            connection.execute("PRAGMA query_only = ON")
            quick_check = [
                tuple(row)
                for row in connection.execute("PRAGMA quick_check").fetchall()
            ]
            if quick_check != [("ok",)]:
                raise sqlite3.DatabaseError(f"quick_check 未通过: {quick_check!r}")
            tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if "stage_tasks" in tables:
                if RunRepository._table_has_column(
                    connection, "stage_tasks", "run_id"
                ):
                    owners = [
                        str(row[0])
                        for row in connection.execute(
                            "SELECT DISTINCT run_id FROM stage_tasks"
                        ).fetchall()
                    ]
                else:
                    owners = [
                        str(row[0]).split(":", 1)[0]
                        for row in connection.execute(
                            "SELECT DISTINCT stage_task_id FROM stage_tasks"
                        ).fetchall()
                    ]
                mismatched = sorted(
                    owner for owner in set(owners) if owner != run_id
                )
                if mismatched:
                    raise sqlite3.DatabaseError(
                        f"隔离库归属 {mismatched} 与认领运行 {run_id} 不符"
                    )
        except (sqlite3.Error, OSError) as error:
            raise ValueError(
                f"操作 {operation_id} 隔离续测库损坏或归属不明，需人工核查: {error}"
            ) from error
        finally:
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass

    def _record_unknown_recovery(
        self, identity, operation_id: str, run_id: str, event: str
    ) -> bool:
        append_event(identity, operation_id, event, run_id=run_id, details={"state": "unknown"})
        raise ValueError(f"操作 {operation_id} 证据不足，已标记人工核查")

    @staticmethod
    def _recover_legacy_claim(identity, claim: dict[str, Any]) -> None:
        claim_path = claim["claim_path"]
        quarantine = claim["quarantine"]
        protocol = claim["event"]
        run_identity = run_lock_identity(identity.root, claim["run_id"])
        # 旧版认领仅清理隔离位置：校验隔离项归属前缀与非链接边界，绝不按 run_id 删原目录。
        if quarantine.name != run_identity.digest and not quarantine.name.startswith(
            f"{run_identity.digest}-"
        ):
            raise ValueError(f"旧版认领隔离目录归属与运行 {claim['run_id']} 不符，需人工核查")
        _ensure_quarantine_safe(quarantine)
        if protocol == "pg01-run-deletion-v1":
            if quarantine.exists():
                if not quarantine.is_dir():
                    raise ValueError(f"旧版运行删除隔离项不是目录，需人工核查: {quarantine}")
                shutil.rmtree(quarantine)
        elif protocol == "pg01-file-discard-v1":
            layout = RunRepository(identity.root).layout(claim["run_id"])
            if not layout.run_directory.exists():
                if quarantine.exists():
                    if not quarantine.is_file():
                        raise ValueError(f"旧版文件撤销隔离项不是普通文件，需人工核查: {quarantine}")
                    quarantine.unlink(missing_ok=True)
            else:
                repository = RunRepository(identity.root)
                with repository._coordinator.hold(
                    identity.root, claim["run_id"], operation="recover-discard",
                    manifest_path=layout.manifest_path,
                ):
                    target = repository._resolve_reference_path(layout, claim["relative_path"])
                    latest = load_run_manifest(layout.manifest_path)
                    registered = any(
                        item.path == claim["relative_path"]
                        for item in (*latest.inputs, *latest.outputs)
                    )
                    if registered and quarantine.exists() and not target.exists():
                        quarantine.replace(target)
                    elif quarantine.exists():
                        if not quarantine.is_file():
                            raise ValueError(f"旧版文件撤销隔离项不是普通文件，需人工核查: {quarantine}")
                        quarantine.unlink()
        claim_path.unlink(missing_ok=True)

    def _has_interrupted_file_discard(self, run_id: str, relative_path: str) -> bool:
        identity = run_lock_identity(self.root, run_id)
        for _path, record in iter_operations(identity):
            if (
                record.get("run_id") == run_id
                and record.get("event") == "file_discard_intent"
                and record.get("details", {}).get("relative_path") == relative_path
                and Path(record.get("details", {}).get("quarantine", "")).exists()
            ):
                return True
        return False

    def _has_pending_run_deletion(self, identity, run_id: str) -> bool:
        legacy = identity.control_directory / "deletions" / f"{identity.digest}.json"
        if legacy.exists():
            return True
        records = [record for _path, record in iter_operations(identity)]
        for record in records:
            if record.get("run_id") != run_id or record.get("event") != "run_delete_intent":
                continue
            operation_id = record.get("operation_id")
            results = [
                item for item in records
                if item.get("operation_id") == operation_id
                and item.get("event") in {"run_delete_result", "run_delete_recovery_result"}
            ]
            quarantine = Path(record.get("details", {}).get("quarantine", ""))
            if any(
                item.get("details", {}).get("state") == "unknown" for item in results
            ) or quarantine.exists() or not any(
                item.get("details", {}).get("state") in {"committed", "aborted"} for item in results
            ):
                return True
        return False

    def _deletion_claim_path(self, run_id: str) -> Path:
        identity = run_lock_identity(self.root, run_id)
        return identity.control_directory / "deletions" / f"{identity.digest}.json"

    def _assert_not_deleted(self, run_id: str) -> None:
        identity = run_lock_identity(self.root, run_id)
        if self._has_pending_run_deletion(identity, run_id):
            raise RunRepositoryLockError(
                f"运行 {run_id} 已认领删除，拒绝新的写入",
                run_id=run_id,
                operation="write",
                commit_state="not_committed",
            )
        claim = self._deletion_claim_path(run_id)
        if claim.exists():
            raise RunRepositoryLockError(
                f"运行 {run_id} 已认领删除，拒绝新的写入: {claim}",
                run_id=run_id,
                operation="write",
                commit_state="not_committed",
            )

    def _quarantine_path(self, category: str, run_id: str, operation_id: str | None = None) -> Path:
        identity = run_lock_identity(self.root, run_id)
        directory = identity.control_directory / category
        if directory.is_symlink() or (
            directory.exists()
            and os.path.normcase(str(directory.resolve())) != os.path.normcase(str(directory))
        ):
            raise ValueError(f"隔离目录是链接或越界位置: {directory}")
        directory.mkdir(parents=True, exist_ok=True)
        suffix = operation_id or uuid.uuid4().hex
        return directory / f"{identity.digest}-{suffix}"

    def _ensure_not_in_mutation(self, run_id: str) -> None:
        if getattr(_MUTATION_STATE, "depth", 0) > 0:
            raise RecursiveManifestMutationError(
                f"运行 {run_id} 的 mutation 回调不得递归调用任意仓储写入口",
                run_id=run_id,
                operation="mutate_manifest",
                commit_state="not_committed",
            )

    @staticmethod
    def _validate_mutation_invariants(
        before: RunManifest,
        after: RunManifest,
        *,
        recovered_stage: str | None = None,
    ) -> None:
        if (
            after.run_id != before.run_id
            or after.created_at != before.created_at
            or after.schema_version != before.schema_version
            or after.config != before.config
        ):
            raise ValueError("mutation 不得改变运行身份、创建时间、schema_version 或配置快照")
        recovering_run = (
            recovered_stage is not None
            and before.status is RunStatus.FAILED
            and after.status is RunStatus.RUNNING
        )
        if before.status is not after.status:
            allowed = RUN_STATUS_TRANSITIONS.get(before.status, frozenset())
            if recovering_run:
                allowed = frozenset({RunStatus.RUNNING})
            if after.status not in allowed:
                raise ValueError(
                    f"运行 {before.run_id} 状态不允许从 {before.status.value} "
                    f"转换到 {after.status.value}"
                )
        elif before.status in TERMINAL_RUN_STATUSES and after.error != before.error:
            raise ValueError("mutation 不得改写运行终态错误")
        if after.status is RunStatus.COMPLETED:
            unfinished = [
                name
                for name, record in after.stages.items()
                if record.status not in (StageStatus.COMPLETED, StageStatus.SKIPPED)
            ]
            if unfinished:
                raise ValueError(
                    f"运行 {before.run_id} 已完成但仍存在未完成阶段: {', '.join(unfinished)}"
                )
        if set(before.stages) != set(after.stages):
            raise ValueError("mutation 不得增加或删除 manifest 阶段")
        for name, previous in before.stages.items():
            current = after.stages[name]
            if previous.status is current.status:
                if previous.status in TERMINAL_STAGE_STATUSES and current != previous:
                    raise ValueError(
                        f"运行 {before.run_id} 阶段 {name} 的终态记录不得改写"
                    )
                if previous.started_at is not None and current.started_at != previous.started_at:
                    raise ValueError(f"运行 {before.run_id} 阶段 {name} 的开始时间不得改写")
                continue
            allowed = STAGE_STATUS_TRANSITIONS.get(previous.status, frozenset())
            if (
                recovered_stage == name
                and previous.status is StageStatus.FAILED
                and current.status is StageStatus.COMPLETED
            ):
                allowed = frozenset({StageStatus.COMPLETED})
            if current.status not in allowed:
                raise ValueError(
                    f"运行 {before.run_id} 阶段 {name} 状态不允许从 "
                    f"{previous.status.value} 转换到 {current.status.value}"
                )
            if previous.started_at is not None and current.started_at != previous.started_at:
                raise ValueError(f"运行 {before.run_id} 阶段 {name} 的开始时间不得改写")
            if current.status in TERMINAL_STAGE_STATUSES and current.ended_at is None:
                raise ValueError(f"运行 {before.run_id} 阶段 {name} 进入终态时必须登记结束时间")

        previous_artifacts = {
            (record.kind, record.source_result): record for record in before.artifacts
        }
        current_artifacts = {
            (record.kind, record.source_result): record for record in after.artifacts
        }
        if not set(previous_artifacts).issubset(current_artifacts):
            raise ValueError("mutation 不得删除已登记的产物记录")
        for key, previous in previous_artifacts.items():
            current = current_artifacts[key]
            if previous.status is current.status:
                if current != previous:
                    raise ValueError(
                        f"运行 {before.run_id} 产物 {key[0].value} 同状态记录不得改写"
                    )
                continue
            allowed = ARTIFACT_STATUS_TRANSITIONS.get(previous.status, frozenset())
            if current.status not in allowed:
                raise ValueError(
                    f"运行 {before.run_id} 产物 {key[0].value} 状态不允许从 "
                    f"{previous.status.value} 转换到 {current.status.value}"
                )
            if previous.created_at is not None and current.created_at != previous.created_at:
                raise ValueError(f"运行 {before.run_id} 产物 {key[0].value} 的创建时间不得改写")

    @staticmethod
    def _classify(relative_path: str) -> str:
        if relative_path.startswith(INPUTS_DIRNAME + "/"):
            return "input"
        if relative_path.startswith(RESULTS_DIRNAME + "/"):
            return "output"
        raise ValueError(
            f"只能登记 {INPUTS_DIRNAME}/ 或 {RESULTS_DIRNAME}/ 下的文件: {relative_path}"
        )


def _ensure_quarantine_safe(quarantine: Path) -> None:
    if quarantine.is_symlink():
        raise ValueError(f"隔离项不得是符号链接: {quarantine}")
    if quarantine.exists() and os.path.normcase(str(quarantine.resolve())) != os.path.normcase(str(quarantine)):
        raise ValueError(f"隔离项不得解析到其它位置: {quarantine}")


def _is_strictly_within(parent: Path, candidate: Path) -> bool:
    parent_text = os.path.normcase(str(parent)).rstrip(os.sep) + os.sep
    candidate_text = os.path.normcase(str(candidate))
    return candidate_text.startswith(parent_text)


def _scan_run_regular_files(run_directory: Path) -> set[str]:
    """独立遍历运行目录收集普通文件相对 POSIX 路径（不读取清单 ``entries``）。"""
    found: set[str] = set()
    for path in sorted(run_directory.rglob("*"), key=lambda item: item.as_posix()):
        if path.is_symlink():
            continue
        if path.is_file():
            found.add(path.relative_to(run_directory).as_posix())
    return found


__all__ = ["PathLike", "RunRepository"]
