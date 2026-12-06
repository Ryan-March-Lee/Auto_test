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

import json
import os
import shutil
import threading
import uuid
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Union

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
from infrastructure.filesystem.atomic_json import read_json, write_json_atomic
from infrastructure.filesystem.paths import PathService
from infrastructure.persistence.json_encoder import NumpyJSONEncoder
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
        with self._coordinator.hold(
            self.root, run_id, operation="discard_file", manifest_path=layout.manifest_path
        ):
            self._assert_not_deleted(run_id)
            baseline = load_run_manifest(layout.manifest_path)
            references = baseline.inputs if category == "input" else baseline.outputs
            reference = next((item for item in references if item.path == normalized), None)
            if only_unregistered and reference is not None:
                return normalized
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
            if not target.is_file():
                raise ValueError(f"拒绝撤销非普通文件: {normalized}")
            quarantine = self._quarantine_path("discards", run_id)
            claim = quarantine.with_suffix(".json")
            write_json_atomic(
                claim,
                {
                    "protocol": "pg01-file-discard-v1",
                    "root": str(run_lock_identity(self.root, run_id).root),
                    "run_id": run_id,
                    "relative_path": normalized,
                    "quarantine": str(quarantine),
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
                if not target.exists():
                    quarantine.replace(target)
                claim.unlink(missing_ok=True)
                raise
            quarantine.unlink(missing_ok=True)
            claim.unlink(missing_ok=True)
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
        claim_path = identity.control_directory / "deletions" / f"{identity.digest}.json"
        with self._coordinator.hold(
            self.root, run_id, operation="discard_run", manifest_path=layout.manifest_path
        ):
            if target.is_symlink():
                raise ValueError(f"运行目录是符号链接，拒绝撤销: {run_id}")
            if not target.exists():
                if claim_path.exists():
                    raise RunRepositoryLockError(
                        f"运行 {run_id} 存在未完成的删除认领，需先恢复或人工处理: {claim_path}",
                        run_id=run_id,
                        operation="discard_run",
                        commit_state="unknown",
                    )
                return layout.run_id
            if not target.is_dir():
                raise NotADirectoryError(f"运行路径不是目录，拒绝撤销: {target}")
            latest = load_run_manifest(layout.manifest_path)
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
            quarantine = self._quarantine_path("runs", run_id)
            claim_path.parent.mkdir(parents=True, exist_ok=True)
            write_json_atomic(
                claim_path,
                {
                    "protocol": "pg01-run-deletion-v1",
                    "root": str(identity.root),
                    "run_id": run_id,
                    "quarantine": str(quarantine),
                    "claimed_at": utc_now_iso(),
                },
            )
            try:
                target.replace(quarantine)
            except (OSError, ValueError, TypeError):
                claim_path.unlink(missing_ok=True)
                raise
            try:
                shutil.rmtree(quarantine)
            except (OSError, ValueError, TypeError):
                raise RunRepositoryLockError(
                    f"运行 {run_id} 已认领并隔离，但清理失败；保留 {quarantine} 供重试: {claim_path}",
                    run_id=run_id,
                    operation="discard_run",
                    commit_state="committed",
                )
            claim_path.unlink(missing_ok=True)
        return layout.run_id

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
            self.verify_file(run_id, reference)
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
        """显式续清本运行根遗留的删除/文件撤销认领，不按旧 run_id 删除新运行。"""
        identity = run_lock_identity(self.root, "recovery")
        recovered: list[str] = []
        claim_paths = (
            *(identity.control_directory / "deletions").glob("*.json"),
            *(identity.control_directory / "discards").glob("*.json"),
        )
        for claim_path in sorted(claim_paths):
            claim = read_json(claim_path)
            if Path(claim.get("root", "")) != identity.root:
                raise ValueError(f"运行认领根目录不匹配: {claim_path}")
            quarantine = Path(claim["quarantine"])
            if claim.get("protocol") == "pg01-run-deletion-v1":
                if quarantine.parent != identity.control_directory / "runs":
                    raise ValueError(f"删除隔离路径越界: {quarantine}")
                if quarantine.exists():
                    shutil.rmtree(quarantine)
            elif claim.get("protocol") == "pg01-file-discard-v1":
                if quarantine.parent != identity.control_directory / "discards":
                    raise ValueError(f"文件撤销隔离路径越界: {quarantine}")
                run_id = claim["run_id"]
                layout = self.layout(run_id)
                if not layout.run_directory.exists():
                    if quarantine.exists():
                        quarantine.unlink()
                    claim_path.unlink(missing_ok=True)
                    recovered.append(claim_path.stem)
                    continue
                with self._coordinator.hold(
                    self.root, run_id, operation="recover-discard",
                    manifest_path=layout.manifest_path,
                ):
                    target = self._resolve_reference_path(
                        layout, claim["relative_path"]
                    )
                    latest = load_run_manifest(layout.manifest_path)
                    registered = any(
                        item.path == claim["relative_path"]
                        for item in (*latest.inputs, *latest.outputs)
                    )
                    if registered and quarantine.exists() and not target.exists():
                        quarantine.replace(target)
                    elif quarantine.exists():
                        quarantine.unlink()
            else:
                raise ValueError(f"未知运行认领协议: {claim_path}")
            claim_path.unlink(missing_ok=True)
            recovered.append(claim_path.stem)
        return tuple(recovered)

    def _deletion_claim_path(self, run_id: str) -> Path:
        identity = run_lock_identity(self.root, run_id)
        return identity.control_directory / "deletions" / f"{identity.digest}.json"

    def _assert_not_deleted(self, run_id: str) -> None:
        claim = self._deletion_claim_path(run_id)
        if claim.exists():
            raise RunRepositoryLockError(
                f"运行 {run_id} 已认领删除，拒绝新的写入: {claim}",
                run_id=run_id,
                operation="write",
                commit_state="not_committed",
            )

    def _quarantine_path(self, category: str, run_id: str) -> Path:
        identity = run_lock_identity(self.root, run_id)
        directory = identity.control_directory / category
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"{identity.digest}-{uuid.uuid4().hex}"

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


__all__ = ["PathLike", "RunRepository"]
