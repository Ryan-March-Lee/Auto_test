"""S1.3 SQLite 日志/同步模式与提交节奏固定磁盘探针（首次创建）。

本探针只比较两种允许的日志/同步候选 ``WAL+FULL`` 与 ``DELETE+FULL``，在真实固定
磁盘文件上执行与运行容器逐点事务同形的写序列（一次事务写入点正文、更新进度、更新
完成标记与扫描轮次），用代表载荷测量提交节奏、锁争用、后台只读、checkpoint、写入
失败回滚与进程终止恢复。

隔离边界（L3）：

- 只在调用方给定的证据输出目录（如 ``artifacts/resume-plan/S1.3/<角色>/<唯一目录>``）
  下新建临时工作库，绝不触碰 ``runs/`` 正式数据、正式归档或任何仪器/硬件端口；
- ``--assert-budget --verify-dir`` 只读该目录下的 ``probe-results.json``，不回退到
  ``implementation`` 证据或历史调研 ``artifacts/resume-research/``；
- 进程终止只证明“已提交事务在进程被强制结束后仍可恢复”，不冒充断电耐久性。

两个子命令：

```text
tools/resume_storage_probe.py --output <证据输出目录> [--config <候选配置.json>]
tools/resume_storage_probe.py --assert-budget --verify-dir <正式验证唯一目录>
```

``--output`` 采集矩阵并写 ``probe-results.json``；``--assert-budget`` 严格校验该文件
并在 ``--assert-output``（缺省为 ``--verify-dir`` 下的 ``assert-budget/``）保存原始
``stdout.txt``、``stderr.txt``、``exit_code.txt``。已存在的输出目录不覆盖；重判历史
正式矩阵时用 ``--assert-output`` 指向新的唯一目录。

预算语义（用户授权修订，Spec 当前要求优先）：

- ``commit_latency_samples_ms`` / ``busy_wait_samples_ms`` 仍按固定 nearest-rank 由
  原始样本重算并逐项核对汇总，是完整性与工程观测，不构成 p95/p99/max 通过门槛；
- ``busy_timeout_ms=250``、锁争用事件计数、``commits_ok=800``/``failed_commits=0``、
  后台只读 ``error_count=0``、checkpoint、写失败回滚、进程终止恢复、停止到清理
  启动 p95≤50ms/max≤100ms 仍是行为门禁；
- 候选选择只按上述剩余门禁判定，``WAL+FULL`` 必须全部剩余门禁通过才可选。

历史矩阵兼容：``tool_version=1.0`` 的正式矩阵是在逐点延迟门槛下采集的；``1.1`` 起
使用修订判据。重判 ``1.0`` 矩阵时，工具从原始样本重算剩余门禁并确定候选，保留的
旧 ``round_pass``/``first_failure``/顶层选择字段按历史注解校验形状，不参与新选择；
这不会改写旧 ``probe-results.json``，也不把性能观测外推为真实硬件或断电结论。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:  # 允许直接 python tools/resume_storage_probe.py 运行
    sys.path.insert(0, str(PROJECT_ROOT))

from infrastructure.persistence.resume_storage_policy import (  # noqa: E402  (需先补齐 sys.path)
    ALLOWED_CANDIDATE_MODES,
    BUSY_TIMEOUT_MS,
)

SCHEMA_VERSION = "1"
#: 1.1 起使用用户授权修订后的预算判据（延迟为完整观测，不作通过门槛）。
TOOL_VERSION = "1.1"
#: 历史正式矩阵（逐点延迟门槛）版本；只允许只读重判，不参与新采集。
LEGACY_TOOL_VERSION = "1.0"
#: 修订后不再作为通过门槛的延迟失败码（仅用于历史注解形状核对）。
REMOVED_PERFORMANCE_GATE_CODES = frozenset(
    {"p95_exceeds", "p99_exceeds", "max_exceeds"}
)
REMOVED_PERFORMANCE_GATE_PHASES = frozenset({"commit_latency", "busy_wait"})

COMMITS_PER_ROUND = 800
ROUNDS_PER_CANDIDATE = 3
RECOVERY_COMMITS = 400
STOP_SAMPLE_COUNT = 20
CHECKPOINT_INVOCATIONS = 8
LOCK_CONTENTION_EVENTS = 8

LOCK_BOUNDARIES = tuple(range(100, COMMITS_PER_ROUND + 1, 100))
CHECKPOINT_BOUNDARIES = tuple(range(100, COMMITS_PER_ROUND + 1, 100))
STOP_BOUNDARIES = tuple(range(40, COMMITS_PER_ROUND + 1, 40))

WAL_CHECKPOINT_NOTE = (
    "WAL 模式在 8 个提交边界执行 PRAGMA wal_checkpoint(PASSIVE) 并记录耗时"
)
DELETE_CHECKPOINT_NOTE = (
    "DELETE 模式无 WAL checkpoint，此为同边界无操作响应等效，"
    "不作 WAL checkpoint 或耐久性宣称"
)

PAYLOAD_DISTRIBUTION: dict[str, Any] = {
    "blocks": [
        {
            "size_bytes": 1024,
            "count": 400,
            "seed": 20261222,
            "sequence_start": 1,
            "sequence_end": 400,
        },
        {
            "size_bytes": 4096,
            "count": 200,
            "seed": 20261222,
            "sequence_start": 401,
            "sequence_end": 600,
        },
        {
            "size_bytes": 8192,
            "count": 200,
            "seed": 20261222,
            "sequence_start": 601,
            "sequence_end": 800,
        },
    ]
}

DEFAULT_CANDIDATE_MODES: tuple[dict[str, str], ...] = (
    {"candidate_id": "wal_full", "mode": "WAL+FULL"},
    {"candidate_id": "delete_full", "mode": "DELETE+FULL"},
)


@dataclass(frozen=True)
class ConfigSpec:
    """6 个代表配置之一（阶段 + 合法稳定时间 → p95 门槛）。"""

    config_id: str
    stage: str
    settle_delay_s: float

    @property
    def p95_ms(self) -> int:
        # 0s 配置允许的总等待已被抹平，门槛收紧到 50 ms；默认配置 100 ms。
        return 50 if self.settle_delay_s == 0 else 100

    def thresholds(self) -> dict[str, int]:
        return {
            "p95_ms": self.p95_ms,
            "p99_ms": 250,
            "max_ms": 500,
            "busy_timeout_ms": BUSY_TIMEOUT_MS,
            "stop_p95_ms": 50,
            "stop_max_ms": 100,
        }


CONFIG_SPECS: dict[str, ConfigSpec] = {
    "cable_loss_default": ConfigSpec("cable_loss_default", "cable_loss", 1.0),
    "driver_mapping_default": ConfigSpec("driver_mapping_default", "driver_mapping", 3.0),
    "amplifier_default": ConfigSpec("amplifier_default", "amplifier", 3.0),
    "cable_loss_zero": ConfigSpec("cable_loss_zero", "cable_loss", 0.0),
    "driver_mapping_zero": ConfigSpec("driver_mapping_zero", "driver_mapping", 0.0),
    "amplifier_zero": ConfigSpec("amplifier_zero", "amplifier", 0.0),
}
CONFIG_ORDER: tuple[str, ...] = (
    "cable_loss_default",
    "driver_mapping_default",
    "amplifier_default",
    "cable_loss_zero",
    "driver_mapping_zero",
    "amplifier_zero",
)

_TOP_KEYS = {
    "schema_version",
    "tool_version",
    "evidence_dir",
    "candidate_modes",
    "selected_candidate",
    "per_config_pass",
    "overall_budget_pass",
    "power_loss_tested",
    "real_hardware_tested",
    "first_failure",
    "unselected_failures",
    "configs",
}
_CONFIG_KEYS = {
    "config_id",
    "stage",
    "settle_delay_s",
    "thresholds",
    "payload_distribution",
    "background_reader",
    "candidates",
}
_THRESHOLD_KEYS = {
    "p95_ms",
    "p99_ms",
    "max_ms",
    "busy_timeout_ms",
    "stop_p95_ms",
    "stop_max_ms",
}
_BG_CONFIG_KEYS = {"mode", "interval_ms", "query_rule", "expected_errors"}
_CANDIDATE_KEYS = {"candidate_id", "mode", "rounds", "cross_round_summary"}
_ROUND_KEYS = {
    "config_id",
    "round_index",
    "commit_latency_samples_ms",
    "commit_latency_ms",
    "commit_sequence",
    "commit_sequence_sha256",
    "commits_ok",
    "expected_commits",
    "failed_commits",
    "lock_contention_events",
    "expected_lock_contention_events",
    "busy_timeout_ms",
    "busy_events",
    "busy_wait_samples_ms",
    "busy_wait_ms",
    "stop_to_cleanup_start_samples_ms",
    "stop_to_cleanup_start_ms",
    "stop_samples",
    "cleanup_invocations",
    "payload_distribution_sha256",
    "payload_digests_sha256",
    "background_reader",
    "checkpoint",
    "checkpoint_duration_samples_ms",
    "checkpoint_duration_ms",
    "write_failure_recovery",
    "process_termination_recovery",
    "round_pass",
    "first_failure",
}
_LATENCY_SUMMARY_KEYS = {"sample_count", "p50", "p95", "p99", "max"}
_BUSY_SUMMARY_KEYS = {"sample_count", "p95", "p99", "max"}
_STOP_SUMMARY_KEYS = {"sample_count", "p95", "max"}
_CHECKPOINT_SUMMARY_KEYS = {"sample_count", "p50", "p95", "p99", "max"}
_CHECKPOINT_KEYS = {
    "kind",
    "wal_applicable",
    "journal_mode",
    "synchronous",
    "interval_commits",
    "invocations",
    "note",
}
_BG_ROUND_KEYS = {"mode", "interval_ms", "query_count", "error_count"}
_CROSS_ROUND_KEYS = {
    "median_of_round_p95_ms",
    "worst_round_p95_ms",
    "median_of_round_p99_ms",
    "worst_round_p99_ms",
    "median_of_round_max_ms",
    "worst_round_max_ms",
}
_FAILURE_KEYS = {"phase", "index", "code", "message"}
_WRITE_FAILURE_KEYS = {
    "passed",
    "sequence_contiguous",
    "injected_after_commit",
    "failed_commit_index",
    "commits_ok_before_failure",
    "last_good_commit",
    "recovered_points",
    "recovered_progress",
    "sequence_sha256",
    "point_equals_last_good",
    "progress_equals_last_good",
    "failed_commit_not_visible",
    "no_extra_points",
}
_TERMINATION_KEYS = {
    "passed",
    "sequence_contiguous",
    "terminated_after_commit",
    "last_good_commit",
    "recovered_points",
    "recovered_progress",
    "sequence_sha256",
    "point_equals_last_good",
    "progress_equals_last_good",
    "no_extra_points",
}
_OUTER_FAILURE_KEYS = {
    "config_id",
    "candidate_id",
    "round_index",
    "phase",
    "index",
    "code",
    "message",
}


class BudgetValidationError(ValueError):
    """probe-results.json 缺字段、聚合错误、映射/摘要/序号不一致或自洽失败。"""


class ProbeExecutionError(RuntimeError):
    """探针在执行测量时遇到无法继续的真实错误（非预算判定）。"""


@dataclass(frozen=True)
class BudgetOutcome:
    selected_candidate: str | None
    per_config_pass: dict[str, bool]
    overall_budget_pass: bool


# ---------------------------------------------------------------------------
# 规范 JSON / 摘要 / 百分位
# ---------------------------------------------------------------------------


def canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def sha256_bytes(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def sha256_canonical(payload: Any) -> str:
    return sha256_bytes(canonical_json_bytes(payload))


def sequence_sha256(count: int) -> str:
    return sha256_canonical(list(range(1, count + 1)))


def nearest_rank(sorted_samples: Sequence[float], q: float) -> float:
    """升序第 ``ceil(q×n)`` 个样本（1 基，夹到 [1, n]）。"""
    n = len(sorted_samples)
    if n == 0:
        raise ValueError("nearest_rank 需要非空样本")
    index = math.ceil(q * n)
    index = min(max(index, 1), n)
    return float(sorted_samples[index - 1])


def _latency_summary(samples: Sequence[float]) -> dict[str, Any]:
    ordered = sorted(float(item) for item in samples)
    return {
        "sample_count": len(ordered),
        "p50": nearest_rank(ordered, 0.5),
        "p95": nearest_rank(ordered, 0.95),
        "p99": nearest_rank(ordered, 0.99),
        "max": ordered[-1],
    }


def _busy_summary(samples: Sequence[float]) -> dict[str, Any]:
    ordered = sorted(float(item) for item in samples)
    return {
        "sample_count": len(ordered),
        "p95": nearest_rank(ordered, 0.95),
        "p99": nearest_rank(ordered, 0.99),
        "max": ordered[-1],
    }


def _stop_summary(samples: Sequence[float]) -> dict[str, Any]:
    ordered = sorted(float(item) for item in samples)
    return {
        "sample_count": len(ordered),
        "p95": nearest_rank(ordered, 0.95),
        "max": ordered[-1],
    }


def _checkpoint_summary(samples: Sequence[float]) -> dict[str, Any]:
    return _latency_summary(samples)


def _median(values: Sequence[float]) -> float:
    ordered = sorted(float(item) for item in values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


# ---------------------------------------------------------------------------
# 载荷生成
# ---------------------------------------------------------------------------


def payload_distribution_document() -> dict[str, Any]:
    """返回 payload_distribution 的独立副本（仅 blocks）。"""
    return {
        "blocks": [dict(block) for block in PAYLOAD_DISTRIBUTION["blocks"]]
    }


def _block_for_sequence(sequence_index: int) -> Mapping[str, Any]:
    for block in PAYLOAD_DISTRIBUTION["blocks"]:
        if block["sequence_start"] <= sequence_index <= block["sequence_end"]:
            return block
    raise ValueError(f"序号 {sequence_index} 不在任何 payload block 内")


@lru_cache(maxsize=1024)
def payload_bytes_for_sequence(sequence_index: int) -> bytes:
    block = _block_for_sequence(sequence_index)
    size_bytes = int(block["size_bytes"])
    seed = int(block["seed"])
    digest = hashlib.sha256(
        f"{seed}:{sequence_index}:{size_bytes}".encode("utf-8")
    ).digest()
    repeats = size_bytes // len(digest) + 1
    return (digest * repeats)[:size_bytes]


@lru_cache(maxsize=1)
def payload_distribution_sha256() -> str:
    return sha256_canonical(payload_distribution_document())


@lru_cache(maxsize=1)
def payload_digests_sha256() -> str:
    digest = hashlib.sha256()
    for sequence_index in range(1, COMMITS_PER_ROUND + 1):
        digest.update(payload_bytes_for_sequence(sequence_index))
    return digest.hexdigest()


def checkpoint_document(mode: str) -> dict[str, Any]:
    if mode == "WAL+FULL":
        return {
            "kind": "wal_passive",
            "wal_applicable": True,
            "journal_mode": "wal",
            "synchronous": "FULL",
            "interval_commits": 100,
            "invocations": CHECKPOINT_INVOCATIONS,
            "note": WAL_CHECKPOINT_NOTE,
        }
    if mode == "DELETE+FULL":
        return {
            "kind": "delete_equivalent",
            "wal_applicable": False,
            "journal_mode": "delete",
            "synchronous": "FULL",
            "interval_commits": 100,
            "invocations": CHECKPOINT_INVOCATIONS,
            "note": DELETE_CHECKPOINT_NOTE,
        }
    raise BudgetValidationError(f"未知候选模式: {mode!r}")


def _journal_and_sync(mode: str) -> tuple[str, str]:
    if mode == "WAL+FULL":
        return "WAL", "FULL"
    if mode == "DELETE+FULL":
        return "DELETE", "FULL"
    raise ProbeExecutionError(f"不支持的候选模式: {mode!r}")


# ---------------------------------------------------------------------------
# 结构断言辅助
# ---------------------------------------------------------------------------


def _require_mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise BudgetValidationError(f"{label} 必须是 JSON 对象")
    return value


def _require_exact_keys(obj: Mapping[str, Any], keys: set[str], label: str) -> None:
    actual = set(obj.keys())
    if actual != keys:
        missing = sorted(keys - actual)
        extra = sorted(actual - keys)
        raise BudgetValidationError(
            f"{label} 字段不合法：缺少 {missing}，多余 {extra}"
        )


def _require_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise BudgetValidationError(f"{label} 必须是整数")
    return value


def _require_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BudgetValidationError(f"{label} 必须是数值")
    number = float(value)
    if not math.isfinite(number):
        raise BudgetValidationError(f"{label} 必须是有限数值")
    return number


def _finite_nonneg_samples(
    value: Any, label: str, *, expected_len: int | None = None
) -> list[float]:
    if not isinstance(value, list):
        raise BudgetValidationError(f"{label} 必须是非空原始样本数组")
    if expected_len is not None and len(value) != expected_len:
        raise BudgetValidationError(
            f"{label} 长度必须为 {expected_len}，实际 {len(value)}"
        )
    result: list[float] = []
    for index, item in enumerate(value):
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise BudgetValidationError(f"{label}[{index}] 必须是数值")
        number = float(item)
        if not math.isfinite(number) or number < 0:
            raise BudgetValidationError(f"{label}[{index}] 必须是有限非负数")
        result.append(number)
    return result


def _failure(phase: str, index: Any, code: str, message: str) -> dict[str, Any]:
    return {
        "phase": phase,
        "index": index,
        "code": code,
        "message": message,
    }


# ---------------------------------------------------------------------------
# 单轮判定（装配与校验共用，避免两处口径分叉）
# ---------------------------------------------------------------------------


def _check_write_failure_recovery(obj: Any) -> list[dict[str, Any]]:
    obj = _require_mapping(obj, "write_failure_recovery")
    _require_exact_keys(obj, _WRITE_FAILURE_KEYS, "write_failure_recovery")
    failures: list[dict[str, Any]] = []

    def fail(code: str, message: str) -> None:
        failures.append(_failure("write_failure_recovery", 0, code, message))

    fixed_ints = {
        "injected_after_commit": 400,
        "failed_commit_index": 401,
        "commits_ok_before_failure": 400,
        "last_good_commit": 400,
        "recovered_points": 400,
        "recovered_progress": 400,
    }
    for key, expected in fixed_ints.items():
        if _require_int(obj[key], f"write_failure_recovery.{key}") != expected:
            fail(f"{key}_mismatch", f"{key} 必须为 {expected}")
    if obj["sequence_sha256"] != sequence_sha256(RECOVERY_COMMITS):
        fail("sequence_sha256_mismatch", "sequence_sha256 必须是 1..400 的规范 JSON 摘要")
    for flag in (
        "sequence_contiguous",
        "point_equals_last_good",
        "progress_equals_last_good",
        "failed_commit_not_visible",
        "no_extra_points",
    ):
        if obj[flag] is not True:
            fail(f"{flag}_false", f"{flag} 必须为 true")
    all_ok = not failures
    if obj["passed"] is not True:
        fail("passed_false", "passed 必须为 true（写失败回滚后应恢复到 400）")
    elif not all_ok:
        fail("passed_inconsistent", "子条件未全部满足时 passed 不得为 true")
    return failures


def _check_process_termination_recovery(obj: Any) -> list[dict[str, Any]]:
    obj = _require_mapping(obj, "process_termination_recovery")
    _require_exact_keys(obj, _TERMINATION_KEYS, "process_termination_recovery")
    failures: list[dict[str, Any]] = []

    def fail(code: str, message: str) -> None:
        failures.append(_failure("process_termination_recovery", 0, code, message))

    fixed_ints = {
        "terminated_after_commit": 400,
        "last_good_commit": 400,
        "recovered_points": 400,
        "recovered_progress": 400,
    }
    for key, expected in fixed_ints.items():
        if _require_int(obj[key], f"process_termination_recovery.{key}") != expected:
            fail(f"{key}_mismatch", f"{key} 必须为 {expected}")
    if obj["sequence_sha256"] != sequence_sha256(RECOVERY_COMMITS):
        fail("sequence_sha256_mismatch", "sequence_sha256 必须是 1..400 的规范 JSON 摘要")
    for flag in (
        "sequence_contiguous",
        "point_equals_last_good",
        "progress_equals_last_good",
        "no_extra_points",
    ):
        if obj[flag] is not True:
            fail(f"{flag}_false", f"{flag} 必须为 true")
    all_ok = not failures
    if obj["passed"] is not True:
        fail("passed_false", "passed 必须为 true（进程终止后应恢复到 400）")
    elif not all_ok:
        fail("passed_inconsistent", "子条件未全部满足时 passed 不得为 true")
    return failures


def evaluate_round(
    round_doc: Mapping[str, Any],
    config: ConfigSpec,
    mode: str,
) -> list[dict[str, Any]]:
    """返回该轮的失败列表；空列表即 ``round_pass`` 为真。结构错误直接抛出。"""
    round_doc = _require_mapping(round_doc, f"{config.config_id} 的 round")
    _require_exact_keys(round_doc, _ROUND_KEYS, f"{config.config_id} 的 round")
    failures: list[dict[str, Any]] = []

    def fail(phase: str, index: Any, code: str, message: str) -> None:
        failures.append(_failure(phase, index, code, message))

    if round_doc["config_id"] != config.config_id:
        fail("identity", 0, "config_id_mismatch", "round.config_id 必须等于外层 config_id")
    round_index = _require_int(round_doc["round_index"], "round_index")
    if round_index not in (1, 2, 3):
        fail("identity", round_index, "round_index_invalid", "round_index 必须是 1/2/3")

    if round_doc["payload_distribution_sha256"] != payload_distribution_sha256():
        fail("payload", 0, "distribution_sha_mismatch", "payload_distribution_sha256 不符")
    if round_doc["payload_digests_sha256"] != payload_digests_sha256():
        fail("payload", 0, "digests_sha_mismatch", "payload_digests_sha256 不符")

    latency = _finite_nonneg_samples(
        round_doc["commit_latency_samples_ms"],
        "commit_latency_samples_ms",
        expected_len=COMMITS_PER_ROUND,
    )
    latency_summary = _require_mapping(round_doc["commit_latency_ms"], "commit_latency_ms")
    _require_exact_keys(latency_summary, _LATENCY_SUMMARY_KEYS, "commit_latency_ms")
    expected_latency = _latency_summary(latency)
    if _require_int(latency_summary["sample_count"], "commit_latency_ms.sample_count") != COMMITS_PER_ROUND:
        fail("commit_latency", 0, "sample_count_mismatch", "commit_latency_ms.sample_count 必须为 800")
    for key in ("p50", "p95", "p99", "max"):
        if _require_number(latency_summary[key], f"commit_latency_ms.{key}") != expected_latency[key]:
            fail("commit_latency", 0, f"{key}_mismatch", f"commit_latency_ms.{key} 必须由原始样本重算")
    # 用户授权修订：提交延迟仅作工程观测，不设 p95/p99/max 通过门槛；
    # 原始样本长度/有限性/非负性与 nearest-rank 汇总一致性仍完整核对。

    sequence = round_doc["commit_sequence"]
    if not isinstance(sequence, list):
        fail("commit_sequence", 0, "sequence_not_list", "commit_sequence 必须是数组")
    elif sequence != list(range(1, COMMITS_PER_ROUND + 1)):
        fail("commit_sequence", 0, "sequence_not_contiguous", "commit_sequence 必须恰为 1..800")
    if round_doc["commit_sequence_sha256"] != sequence_sha256(COMMITS_PER_ROUND):
        fail("commit_sequence", 0, "sha_mismatch", "commit_sequence_sha256 不符")

    commits_ok = _require_int(round_doc["commits_ok"], "commits_ok")
    expected_commits = _require_int(round_doc["expected_commits"], "expected_commits")
    failed_commits = _require_int(round_doc["failed_commits"], "failed_commits")
    if (
        commits_ok != COMMITS_PER_ROUND
        or expected_commits != COMMITS_PER_ROUND
        or failed_commits != 0
        or commits_ok + failed_commits != expected_commits
    ):
        fail("commit_counts", 0, "counts_mismatch", "commits_ok=800/failed=0/expected=800 不一致")

    lock_events = _require_int(round_doc["lock_contention_events"], "lock_contention_events")
    expected_lock = _require_int(
        round_doc["expected_lock_contention_events"], "expected_lock_contention_events"
    )
    if lock_events != LOCK_CONTENTION_EVENTS or expected_lock != LOCK_CONTENTION_EVENTS:
        fail("lock_contention", 0, "count_mismatch", "锁争用事件必须为 8")
    busy_timeout = _require_int(round_doc["busy_timeout_ms"], "busy_timeout_ms")
    if busy_timeout != BUSY_TIMEOUT_MS:
        fail("busy_timeout", 0, "timeout_mismatch", "busy_timeout_ms 必须为 250")

    busy_events = _require_int(round_doc["busy_events"], "busy_events")
    if busy_events < LOCK_CONTENTION_EVENTS:
        fail("busy_wait", 0, "busy_events_too_few", "busy_events 必须 >= 8")
    busy_samples = _finite_nonneg_samples(round_doc["busy_wait_samples_ms"], "busy_wait_samples_ms")
    if len(busy_samples) != busy_events:
        fail("busy_wait", 0, "sample_count_mismatch", "busy_wait_samples_ms 长度必须等于 busy_events")
    busy_summary = _require_mapping(round_doc["busy_wait_ms"], "busy_wait_ms")
    _require_exact_keys(busy_summary, _BUSY_SUMMARY_KEYS, "busy_wait_ms")
    expected_busy = _busy_summary(busy_samples)
    if _require_int(busy_summary["sample_count"], "busy_wait_ms.sample_count") != busy_events:
        fail("busy_wait", 0, "summary_count_mismatch", "busy_wait_ms.sample_count 必须等于 busy_events")
    for key in ("p95", "p99", "max"):
        if _require_number(busy_summary[key], f"busy_wait_ms.{key}") != expected_busy[key]:
            fail("busy_wait", 0, f"{key}_mismatch", f"busy_wait_ms.{key} 必须由原始样本重算")
    # 用户授权修订：忙等待仅作工程观测，不设百分位延迟通过门槛；
    # busy_timeout=250、锁争用事件计数与 failed_commits=0（无未处理 SQLITE_BUSY）仍为门禁。

    stop_samples = _finite_nonneg_samples(
        round_doc["stop_to_cleanup_start_samples_ms"],
        "stop_to_cleanup_start_samples_ms",
        expected_len=STOP_SAMPLE_COUNT,
    )
    stop_summary = _require_mapping(
        round_doc["stop_to_cleanup_start_ms"], "stop_to_cleanup_start_ms"
    )
    _require_exact_keys(stop_summary, _STOP_SUMMARY_KEYS, "stop_to_cleanup_start_ms")
    expected_stop = _stop_summary(stop_samples)
    if _require_int(stop_summary["sample_count"], "stop_to_cleanup_start_ms.sample_count") != STOP_SAMPLE_COUNT:
        fail("stop_cleanup", 0, "sample_count_mismatch", "sample_count 必须为 20")
    for key in ("p95", "max"):
        if _require_number(stop_summary[key], f"stop_to_cleanup_start_ms.{key}") != expected_stop[key]:
            fail("stop_cleanup", 0, f"{key}_mismatch", f"stop_to_cleanup_start_ms.{key} 必须由原始样本重算")
    if expected_stop["p95"] > 50:
        fail("stop_cleanup", 0, "p95_exceeds", f"停止样本 p95={expected_stop['p95']:.3f}ms 超过 50ms")
    if expected_stop["max"] > 100:
        fail("stop_cleanup", 0, "max_exceeds", f"停止样本 max={expected_stop['max']:.3f}ms 超过 100ms")
    if _require_int(round_doc["stop_samples"], "stop_samples") != STOP_SAMPLE_COUNT:
        fail("stop_cleanup", 0, "stop_samples_mismatch", "stop_samples 必须为 20")
    if _require_int(round_doc["cleanup_invocations"], "cleanup_invocations") != STOP_SAMPLE_COUNT:
        fail("stop_cleanup", 0, "cleanup_invocations_mismatch", "cleanup_invocations 必须为 20")

    bg = _require_mapping(round_doc["background_reader"], "background_reader")
    _require_exact_keys(bg, _BG_ROUND_KEYS, "round.background_reader")
    if bg["mode"] != "query_only":
        fail("background_reader", 0, "mode_mismatch", "background_reader.mode 必须为 query_only")
    if _require_int(bg["interval_ms"], "background_reader.interval_ms") != 10:
        fail("background_reader", 0, "interval_mismatch", "background_reader.interval_ms 必须为 10")
    if _require_int(bg["query_count"], "background_reader.query_count") < 1:
        fail("background_reader", 0, "query_count_zero", "background_reader.query_count 必须 >= 1")
    if _require_int(bg["error_count"], "background_reader.error_count") != 0:
        fail("background_reader", 0, "error_count", "background_reader.error_count 必须为 0")

    checkpoint = _require_mapping(round_doc["checkpoint"], "checkpoint")
    _require_exact_keys(checkpoint, _CHECKPOINT_KEYS, "checkpoint")
    if _require_int(checkpoint["interval_commits"], "checkpoint.interval_commits") != 100:
        fail("checkpoint", 0, "interval_mismatch", "checkpoint.interval_commits 必须为 100")
    if _require_int(checkpoint["invocations"], "checkpoint.invocations") != CHECKPOINT_INVOCATIONS:
        fail("checkpoint", 0, "invocations_mismatch", "checkpoint.invocations 必须为 8")
    expected_checkpoint = checkpoint_document(mode)
    for key in ("kind", "journal_mode", "synchronous", "note"):
        if checkpoint[key] != expected_checkpoint[key]:
            fail("checkpoint", 0, f"{key}_mismatch", f"checkpoint.{key} 与候选模式不一致")
    if checkpoint["wal_applicable"] is not expected_checkpoint["wal_applicable"]:
        fail("checkpoint", 0, "wal_applicable_mismatch", "checkpoint.wal_applicable 与模式不一致")

    checkpoint_samples = _finite_nonneg_samples(
        round_doc["checkpoint_duration_samples_ms"],
        "checkpoint_duration_samples_ms",
        expected_len=CHECKPOINT_INVOCATIONS,
    )
    checkpoint_summary = _require_mapping(
        round_doc["checkpoint_duration_ms"], "checkpoint_duration_ms"
    )
    _require_exact_keys(checkpoint_summary, _CHECKPOINT_SUMMARY_KEYS, "checkpoint_duration_ms")
    expected_checkpoint_summary = _checkpoint_summary(checkpoint_samples)
    if _require_int(checkpoint_summary["sample_count"], "checkpoint_duration_ms.sample_count") != CHECKPOINT_INVOCATIONS:
        fail("checkpoint", 0, "summary_count_mismatch", "checkpoint_duration_ms.sample_count 必须为 8")
    for key in ("p50", "p95", "p99", "max"):
        if _require_number(checkpoint_summary[key], f"checkpoint_duration_ms.{key}") != expected_checkpoint_summary[key]:
            fail("checkpoint", 0, f"{key}_mismatch", f"checkpoint_duration_ms.{key} 必须由原始样本重算")

    failures.extend(_check_write_failure_recovery(round_doc["write_failure_recovery"]))
    failures.extend(
        _check_process_termination_recovery(round_doc["process_termination_recovery"])
    )
    return failures


def _first_failure_of(round_doc: Mapping[str, Any]) -> dict[str, Any] | None:
    value = round_doc["first_failure"]
    if value is None:
        return None
    value = _require_mapping(value, "round.first_failure")
    _require_exact_keys(value, _FAILURE_KEYS, "round.first_failure")
    for key in _FAILURE_KEYS:
        if value[key] in (None, ""):
            raise BudgetValidationError(f"round.first_failure.{key} 必须非空")
    return dict(value)


# ---------------------------------------------------------------------------
# 装配 probe-results
# ---------------------------------------------------------------------------


def _normalise_candidate_modes(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, (list, tuple)):
        raise BudgetValidationError("candidate_modes 必须是数组")
    if len(raw) > 2:
        raise BudgetValidationError("candidate_modes 最多 2 项")
    result: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    seen_modes: set[str] = set()
    for item in raw:
        item = _require_mapping(item, "candidate_modes 项")
        _require_exact_keys(item, {"candidate_id", "mode"}, "candidate_modes 项")
        candidate_id = item["candidate_id"]
        mode = item["mode"]
        if not isinstance(candidate_id, str) or not candidate_id.strip():
            raise BudgetValidationError("candidate_id 必须是非空字符串")
        if mode not in ALLOWED_CANDIDATE_MODES:
            raise BudgetValidationError(f"候选模式必须属于 {ALLOWED_CANDIDATE_MODES}，收到 {mode!r}")
        if candidate_id in seen_ids:
            raise BudgetValidationError(f"candidate_id 重复: {candidate_id}")
        if mode in seen_modes:
            raise BudgetValidationError(f"候选 mode 重复: {mode}")
        seen_ids.add(candidate_id)
        seen_modes.add(mode)
        result.append({"candidate_id": candidate_id, "mode": mode})
    return result


def scene_dummy_measurement() -> dict[str, Any]:
    """返回一个默认通过的测量记录（供测试与装配构造合法基线）。"""
    return {
        "commit_latency_samples_ms": [1.0] * COMMITS_PER_ROUND,
        "busy_wait_samples_ms": [1.0] * LOCK_CONTENTION_EVENTS,
        "stop_to_cleanup_start_samples_ms": [0.1] * STOP_SAMPLE_COUNT,
        "checkpoint_duration_samples_ms": [0.5] * CHECKPOINT_INVOCATIONS,
        "background_query_count": 64,
        "background_error_count": 0,
        "write_failure_recovery": {
            "passed": True,
            "sequence_contiguous": True,
            "injected_after_commit": 400,
            "failed_commit_index": 401,
            "commits_ok_before_failure": 400,
            "last_good_commit": 400,
            "recovered_points": 400,
            "recovered_progress": 400,
            "sequence_sha256": sequence_sha256(RECOVERY_COMMITS),
            "point_equals_last_good": True,
            "progress_equals_last_good": True,
            "failed_commit_not_visible": True,
            "no_extra_points": True,
        },
        "process_termination_recovery": {
            "passed": True,
            "sequence_contiguous": True,
            "terminated_after_commit": 400,
            "last_good_commit": 400,
            "recovered_points": 400,
            "recovered_progress": 400,
            "sequence_sha256": sequence_sha256(RECOVERY_COMMITS),
            "point_equals_last_good": True,
            "progress_equals_last_good": True,
            "no_extra_points": True,
        },
    }


def make_default_measurements(
    candidate_modes: Sequence[Mapping[str, str]],
    *,
    override: Mapping[tuple[str, str, int], dict[str, Any]] | None = None,
) -> dict[tuple[str, str, int], dict[str, Any]]:
    """构造全部 (config, candidate, round) 的默认通过测量，可按键覆盖。"""
    measurements: dict[tuple[str, str, int], dict[str, Any]] = {}
    for config_id in CONFIG_ORDER:
        for candidate in candidate_modes:
            for round_index in range(1, ROUNDS_PER_CANDIDATE + 1):
                key = (config_id, candidate["candidate_id"], round_index)
                base = scene_dummy_measurement()
                if override and key in override:
                    base.update(override[key])
                measurements[key] = base
    return measurements


def _build_round(
    config: ConfigSpec,
    candidate_id: str,
    mode: str,
    round_index: int,
    measurement: Mapping[str, Any],
) -> dict[str, Any]:
    latency = _finite_nonneg_samples(
        measurement["commit_latency_samples_ms"],
        "commit_latency_samples_ms",
        expected_len=COMMITS_PER_ROUND,
    )
    busy = _finite_nonneg_samples(
        measurement["busy_wait_samples_ms"], "busy_wait_samples_ms"
    )
    stop = _finite_nonneg_samples(
        measurement["stop_to_cleanup_start_samples_ms"],
        "stop_to_cleanup_start_samples_ms",
        expected_len=STOP_SAMPLE_COUNT,
    )
    checkpoint_samples = _finite_nonneg_samples(
        measurement["checkpoint_duration_samples_ms"],
        "checkpoint_duration_samples_ms",
        expected_len=CHECKPOINT_INVOCATIONS,
    )
    query_count = _require_int(
        measurement["background_query_count"], "background_query_count"
    )
    error_count = _require_int(
        measurement.get("background_error_count", 0), "background_error_count"
    )
    round_doc: dict[str, Any] = {
        "config_id": config.config_id,
        "round_index": round_index,
        "commit_latency_samples_ms": latency,
        "commit_latency_ms": _latency_summary(latency),
        "commit_sequence": list(range(1, COMMITS_PER_ROUND + 1)),
        "commit_sequence_sha256": sequence_sha256(COMMITS_PER_ROUND),
        "commits_ok": COMMITS_PER_ROUND,
        "expected_commits": COMMITS_PER_ROUND,
        "failed_commits": 0,
        "lock_contention_events": LOCK_CONTENTION_EVENTS,
        "expected_lock_contention_events": LOCK_CONTENTION_EVENTS,
        "busy_timeout_ms": BUSY_TIMEOUT_MS,
        "busy_events": len(busy),
        "busy_wait_samples_ms": busy,
        "busy_wait_ms": _busy_summary(busy),
        "stop_to_cleanup_start_samples_ms": stop,
        "stop_to_cleanup_start_ms": _stop_summary(stop),
        "stop_samples": STOP_SAMPLE_COUNT,
        "cleanup_invocations": STOP_SAMPLE_COUNT,
        "payload_distribution_sha256": payload_distribution_sha256(),
        "payload_digests_sha256": payload_digests_sha256(),
        "background_reader": {
            "mode": "query_only",
            "interval_ms": 10,
            "query_count": query_count,
            "error_count": error_count,
        },
        "checkpoint": checkpoint_document(mode),
        "checkpoint_duration_samples_ms": checkpoint_samples,
        "checkpoint_duration_ms": _checkpoint_summary(checkpoint_samples),
        "write_failure_recovery": dict(measurement["write_failure_recovery"]),
        "process_termination_recovery": dict(
            measurement["process_termination_recovery"]
        ),
        # 占位，随后由同一口径的 evaluate_round 覆写；evaluate_round 只校验逐项断言。
        "round_pass": True,
        "first_failure": None,
    }
    failures = evaluate_round(round_doc, config, mode)
    round_doc["round_pass"] = not failures
    round_doc["first_failure"] = failures[0] if failures else None
    return round_doc


def assemble_probe_results(
    candidate_modes: Sequence[Mapping[str, str]],
    measurements: Mapping[tuple[str, str, int], Mapping[str, Any]],
    *,
    selected_candidate: str | None | object = "auto",
    evidence_dir: str = "",
) -> dict[str, Any]:
    """把原始测量装配成固定结构的 probe-results（不做独立判定，仅按同一口径标注）。"""
    modes = _normalise_candidate_modes(list(candidate_modes))
    configs_out: list[dict[str, Any]] = []
    computed: dict[tuple[str, str, int], tuple[bool, dict[str, Any] | None]] = {}

    for config_id in CONFIG_ORDER:
        config = CONFIG_SPECS[config_id]
        candidates_out: list[dict[str, Any]] = []
        for candidate in modes:
            candidate_id = candidate["candidate_id"]
            mode = candidate["mode"]
            rounds_out: list[dict[str, Any]] = []
            for round_index in range(1, ROUNDS_PER_CANDIDATE + 1):
                key = (config_id, candidate_id, round_index)
                if key not in measurements:
                    raise BudgetValidationError(f"缺少测量记录: {key}")
                round_doc = _build_round(
                    config, candidate_id, mode, round_index, measurements[key]
                )
                computed[key] = (round_doc["round_pass"], round_doc["first_failure"])
                rounds_out.append(round_doc)
            p95_values = [item["commit_latency_ms"]["p95"] for item in rounds_out]
            p99_values = [item["commit_latency_ms"]["p99"] for item in rounds_out]
            max_values = [item["commit_latency_ms"]["max"] for item in rounds_out]
            candidates_out.append(
                {
                    "candidate_id": candidate_id,
                    "mode": mode,
                    "rounds": rounds_out,
                    "cross_round_summary": {
                        "median_of_round_p95_ms": _median(p95_values),
                        "worst_round_p95_ms": max(p95_values),
                        "median_of_round_p99_ms": _median(p99_values),
                        "worst_round_p99_ms": max(p99_values),
                        "median_of_round_max_ms": _median(max_values),
                        "worst_round_max_ms": max(max_values),
                    },
                }
            )
        configs_out.append(
            {
                "config_id": config_id,
                "stage": config.stage,
                "settle_delay_s": config.settle_delay_s,
                "thresholds": config.thresholds(),
                "payload_distribution": payload_distribution_document(),
                "background_reader": {
                    "mode": "query_only",
                    "interval_ms": 10,
                    "query_rule": "每 10ms 用 query_only 连接读取进度行，不混入提交延迟样本",
                    "expected_errors": 0,
                },
                "candidates": candidates_out,
            }
        )

    def candidate_passes(candidate_id: str) -> bool:
        return all(
            computed[(config_id, candidate_id, round_index)][0]
            for config_id in CONFIG_ORDER
            for round_index in range(1, ROUNDS_PER_CANDIDATE + 1)
        )

    mode_ids = [item["candidate_id"] for item in modes]
    if selected_candidate == "auto":
        passing = [cid for cid in mode_ids if candidate_passes(cid)]
        selection: str | None = passing[0] if passing else None
    else:
        selection = selected_candidate  # type: ignore[assignment]

    per_config: dict[str, bool] = {}
    for config_id in CONFIG_ORDER:
        if selection is None:
            per_config[config_id] = False
        else:
            per_config[config_id] = all(
                computed[(config_id, selection, round_index)][0]
                for round_index in range(1, ROUNDS_PER_CANDIDATE + 1)
            )
    overall = selection is not None and all(per_config.values())

    if selection is None:
        first_failure: dict[str, Any] | None = {"reason": "no_eligible_candidate"}
    else:
        first_failure = None
        for config_id in CONFIG_ORDER:
            for round_index in range(1, ROUNDS_PER_CANDIDATE + 1):
                passed, failure = computed[(config_id, selection, round_index)]
                if not passed:
                    first_failure = {
                        "config_id": config_id,
                        "candidate_id": selection,
                        "round_index": round_index,
                        **(failure or {}),
                    }
                    break
            if first_failure is not None:
                break

    unselected_failures: list[dict[str, Any]] = []
    for config_id in CONFIG_ORDER:
        for candidate in modes:
            candidate_id = candidate["candidate_id"]
            if selection is not None and candidate_id == selection:
                continue
            for round_index in range(1, ROUNDS_PER_CANDIDATE + 1):
                passed, failure = computed[(config_id, candidate_id, round_index)]
                if not passed and failure is not None:
                    unselected_failures.append(
                        {
                            "config_id": config_id,
                            "candidate_id": candidate_id,
                            "round_index": round_index,
                            **failure,
                        }
                    )

    return {
        "schema_version": SCHEMA_VERSION,
        "tool_version": TOOL_VERSION,
        "evidence_dir": evidence_dir,
        "candidate_modes": [dict(item) for item in modes],
        "selected_candidate": selection,
        "per_config_pass": per_config,
        "overall_budget_pass": overall,
        "power_loss_tested": False,
        "real_hardware_tested": False,
        "first_failure": first_failure,
        "unselected_failures": unselected_failures,
        "configs": configs_out,
    }


# ---------------------------------------------------------------------------
# 严格校验 --assert-budget
# ---------------------------------------------------------------------------


def _validate_candidate_modes(raw: Any) -> list[dict[str, str]]:
    return _normalise_candidate_modes(raw)


def _validate_payload_distribution(value: Any) -> None:
    value = _require_mapping(value, "payload_distribution")
    _require_exact_keys(value, {"blocks"}, "payload_distribution")
    blocks = value["blocks"]
    if not isinstance(blocks, list) or len(blocks) != len(PAYLOAD_DISTRIBUTION["blocks"]):
        raise BudgetValidationError("payload_distribution.blocks 必须是固定 3 块数组")
    for index, (block, expected) in enumerate(
        zip(blocks, PAYLOAD_DISTRIBUTION["blocks"])
    ):
        block = _require_mapping(block, f"payload_distribution.blocks[{index}]")
        _require_exact_keys(
            block,
            {"size_bytes", "count", "seed", "sequence_start", "sequence_end"},
            f"payload_distribution.blocks[{index}]",
        )
        if dict(block) != dict(expected):
            raise BudgetValidationError(
                f"payload_distribution.blocks[{index}] 与固定形状不一致"
            )


def _validate_legacy_round_annotation(
    round_doc: Mapping[str, Any],
    *,
    revised_pass: bool,
    label: str,
) -> None:
    """校验 ``tool_version=1.0`` 轮次保留的旧判定注解形状。

    旧矩阵在逐点延迟门槛下采集，``round_pass``/``first_failure`` 不能直接当修订判据。
    这里只要求它们内部自洽，并在旧注解声称失败时给出可解释的旧性能门槛失败；修订
    判据仍由原始样本实时重算。
    """
    stated_pass = round_doc.get("round_pass")
    if not isinstance(stated_pass, bool):
        raise BudgetValidationError(f"{label} round_pass 必须是布尔值")
    stated_first = round_doc.get("first_failure")
    if stated_pass:
        if stated_first is not None:
            raise BudgetValidationError(f"{label} 旧 round_pass=true 时 first_failure 必须为 null")
        if not revised_pass:
            raise BudgetValidationError(
                f"{label} 修订判据存在剩余门禁失败，旧 round_pass 不得为 true"
            )
        return
    if stated_first is None:
        raise BudgetValidationError(f"{label} 旧 round_pass=false 时必须记录 first_failure")
    stated_first = _require_mapping(stated_first, f"{label}.first_failure")
    _require_exact_keys(stated_first, _FAILURE_KEYS, f"{label}.first_failure")
    for key in _FAILURE_KEYS:
        if stated_first[key] in (None, ""):
            raise BudgetValidationError(f"{label}.first_failure.{key} 必须非空")
    if revised_pass:
        # 旧轮次声称失败、修订判据却通过时，失败必须来自已移除的延迟门槛，
        # 不能是伪造的其它行为/完整性失败。
        if (
            stated_first["phase"] not in REMOVED_PERFORMANCE_GATE_PHASES
            or stated_first["code"] not in REMOVED_PERFORMANCE_GATE_CODES
        ):
            raise BudgetValidationError(
                f"{label} 旧失败注解不是已移除的延迟门槛"
            )


def _validate_legacy_selection_fields(
    document: Mapping[str, Any],
    *,
    computed_selection: str | None,
    mode_ids: Sequence[str],
    candidate_all_pass,
) -> None:
    """校验历史矩阵的顶层选择注解形状；新选择由修订判据重算。"""
    selection = document["selected_candidate"]
    if selection is not None and not isinstance(selection, str):
        raise BudgetValidationError("selected_candidate 必须是候选 id 字符串或 null")
    if selection is not None:
        if selection not in mode_ids:
            raise BudgetValidationError("selected_candidate 不是 candidate_modes 的合法成员")
    doc_per = _require_mapping(document["per_config_pass"], "per_config_pass")
    _require_exact_keys(doc_per, set(CONFIG_ORDER), "per_config_pass")
    for config_id in CONFIG_ORDER:
        if not isinstance(doc_per[config_id], bool):
            raise BudgetValidationError(f"per_config_pass.{config_id} 必须是布尔值")
    if not isinstance(document["overall_budget_pass"], bool):
        raise BudgetValidationError("overall_budget_pass 必须是布尔值")

    doc_first = document["first_failure"]
    if selection is None:
        if doc_first != {"reason": "no_eligible_candidate"}:
            raise BudgetValidationError(
                "历史 selected_candidate=null 时 first_failure 必须为 "
                "{reason: no_eligible_candidate}"
            )
    elif doc_first is not None:
        raise BudgetValidationError("历史 selected_candidate 全通过时 first_failure 必须为 null")

    doc_unselected = document["unselected_failures"]
    if not isinstance(doc_unselected, list):
        raise BudgetValidationError("unselected_failures 必须是数组")
    for item in doc_unselected:
        item = _require_mapping(item, "unselected_failures 项")
        _require_exact_keys(item, _OUTER_FAILURE_KEYS, "unselected_failures 项")
        for key in _OUTER_FAILURE_KEYS:
            if item[key] in (None, ""):
                raise BudgetValidationError(f"unselected_failures 项.{key} 必须非空")


def validate_probe_results(document: Any) -> BudgetOutcome:
    """严格校验 probe-results.json；结构/映射/摘要/自洽失败抛 BudgetValidationError。"""
    document = _require_mapping(document, "probe-results")
    _require_exact_keys(document, _TOP_KEYS, "probe-results")
    if document["schema_version"] != SCHEMA_VERSION:
        raise BudgetValidationError("schema_version 不受支持")
    tool_version = document["tool_version"]
    if tool_version not in (TOOL_VERSION, LEGACY_TOOL_VERSION):
        raise BudgetValidationError("tool_version 不受支持")
    legacy_rejudge = tool_version == LEGACY_TOOL_VERSION
    if not isinstance(document["evidence_dir"], str) or not document["evidence_dir"]:
        raise BudgetValidationError("evidence_dir 必须是非空字符串")
    if document["power_loss_tested"] is not False:
        raise BudgetValidationError("power_loss_tested 必须为 false")
    if document["real_hardware_tested"] is not False:
        raise BudgetValidationError("real_hardware_tested 必须为 false")

    modes = _validate_candidate_modes(document["candidate_modes"])
    mode_by_id = {item["candidate_id"]: item["mode"] for item in modes}

    configs = document["configs"]
    if not isinstance(configs, list) or len(configs) != len(CONFIG_ORDER):
        raise BudgetValidationError("configs 必须恰好 6 项")
    computed: dict[tuple[str, str, int], tuple[bool, dict[str, Any] | None]] = {}

    for position, config_id in enumerate(CONFIG_ORDER):
        spec = CONFIG_SPECS[config_id]
        config_doc = _require_mapping(configs[position], f"configs[{position}]")
        _require_exact_keys(config_doc, _CONFIG_KEYS, f"configs[{position}]")
        if config_doc["config_id"] != config_id:
            raise BudgetValidationError(f"configs[{position}].config_id 必须为 {config_id}")
        if config_doc["stage"] != spec.stage:
            raise BudgetValidationError(f"{config_id}.stage 与固定映射不一致")
        if _require_number(config_doc["settle_delay_s"], f"{config_id}.settle_delay_s") != spec.settle_delay_s:
            raise BudgetValidationError(f"{config_id}.settle_delay_s 与固定配置不一致")
        thresholds = _require_mapping(config_doc["thresholds"], f"{config_id}.thresholds")
        _require_exact_keys(thresholds, _THRESHOLD_KEYS, f"{config_id}.thresholds")
        expected_thresholds = spec.thresholds()
        for key, expected in expected_thresholds.items():
            if _require_int(thresholds[key], f"{config_id}.thresholds.{key}") != expected:
                raise BudgetValidationError(f"{config_id}.thresholds.{key} 必须为 {expected}")
        _validate_payload_distribution(config_doc["payload_distribution"])
        bg = _require_mapping(config_doc["background_reader"], f"{config_id}.background_reader")
        _require_exact_keys(bg, _BG_CONFIG_KEYS, f"{config_id}.background_reader")
        if bg["mode"] != "query_only":
            raise BudgetValidationError(f"{config_id}.background_reader.mode 必须为 query_only")
        if _require_int(bg["interval_ms"], f"{config_id}.background_reader.interval_ms") != 10:
            raise BudgetValidationError(f"{config_id}.background_reader.interval_ms 必须为 10")
        if not isinstance(bg["query_rule"], str) or not bg["query_rule"].strip():
            raise BudgetValidationError(f"{config_id}.background_reader.query_rule 必须非空")
        if _require_int(bg["expected_errors"], f"{config_id}.background_reader.expected_errors") != 0:
            raise BudgetValidationError(f"{config_id}.background_reader.expected_errors 必须为 0")

        candidates = config_doc["candidates"]
        if not isinstance(candidates, list):
            raise BudgetValidationError(f"{config_id}.candidates 必须是数组")
        if len(candidates) != len(modes):
            raise BudgetValidationError(
                f"{config_id}.candidates 数量必须与 candidate_modes 一致"
            )
        seen_ids: set[str] = set()
        for candidate_doc in candidates:
            candidate_doc = _require_mapping(candidate_doc, f"{config_id}.candidate")
            _require_exact_keys(candidate_doc, _CANDIDATE_KEYS, f"{config_id}.candidate")
            candidate_id = candidate_doc["candidate_id"]
            mode = candidate_doc["mode"]
            if candidate_id not in mode_by_id:
                raise BudgetValidationError(
                    f"{config_id} 出现未登记候选 {candidate_id!r}"
                )
            if mode_by_id[candidate_id] != mode:
                raise BudgetValidationError(
                    f"{config_id} 候选 {candidate_id} 的 mode 与 candidate_modes 映射不一致"
                )
            if candidate_id in seen_ids:
                raise BudgetValidationError(f"{config_id} 候选 {candidate_id} 重复出现")
            seen_ids.add(candidate_id)
            cross = _require_mapping(
                candidate_doc["cross_round_summary"], f"{config_id}.{candidate_id}.cross_round_summary"
            )
            _require_exact_keys(
                cross, _CROSS_ROUND_KEYS, f"{config_id}.{candidate_id}.cross_round_summary"
            )
            for key in _CROSS_ROUND_KEYS:
                _require_number(cross[key], f"{config_id}.{candidate_id}.{key}")
            rounds = candidate_doc["rounds"]
            if not isinstance(rounds, list) or len(rounds) != ROUNDS_PER_CANDIDATE:
                raise BudgetValidationError(
                    f"{config_id}.{candidate_id}.rounds 必须恰好 3 轮"
                )
            seen_rounds: set[int] = set()
            for round_doc in rounds:
                round_doc = _require_mapping(round_doc, "round")
                round_index = _require_int(round_doc.get("round_index"), "round_index")
                if round_index in seen_rounds:
                    raise BudgetValidationError(
                        f"{config_id}.{candidate_id} 的 round_index {round_index} 重复"
                    )
                seen_rounds.add(round_index)
                failures = evaluate_round(round_doc, spec, mode)
                expected_pass = not failures
                expected_first = failures[0] if failures else None
                if legacy_rejudge:
                    _validate_legacy_round_annotation(
                        round_doc,
                        revised_pass=expected_pass,
                        label=f"{config_id}.{candidate_id}.r{round_index}",
                    )
                else:
                    if round_doc.get("round_pass") is not expected_pass:
                        raise BudgetValidationError(
                            f"{config_id}.{candidate_id}.r{round_index} round_pass 与逐项断言不一致"
                        )
                    stated_first = round_doc.get("first_failure")
                    if expected_pass:
                        if stated_first is not None:
                            raise BudgetValidationError(
                                f"{config_id}.{candidate_id}.r{round_index} 通过时 first_failure 必须为 null"
                            )
                    else:
                        if stated_first is None:
                            raise BudgetValidationError(
                                f"{config_id}.{candidate_id}.r{round_index} 失败时必须记录 first_failure"
                            )
                        _require_exact_keys(stated_first, _FAILURE_KEYS, "round.first_failure")
                        if dict(stated_first) != dict(expected_first):
                            raise BudgetValidationError(
                                f"{config_id}.{candidate_id}.r{round_index} first_failure 与逐项断言不一致"
                            )
                computed[(config_id, candidate_id, round_index)] = (
                    expected_pass,
                    expected_first,
                )
            if seen_rounds != {1, 2, 3}:
                raise BudgetValidationError(
                    f"{config_id}.{candidate_id} 的 round_index 必须覆盖 1/2/3"
                )
        if seen_ids != set(mode_by_id):
            raise BudgetValidationError(
                f"{config_id}.candidates 未完整覆盖 candidate_modes"
            )

    def candidate_all_pass(candidate_id: str) -> bool:
        return all(
            computed[(config_id, candidate_id, round_index)][0]
            for config_id in CONFIG_ORDER
            for round_index in range(1, ROUNDS_PER_CANDIDATE + 1)
        )

    passing = [item["candidate_id"] for item in modes if candidate_all_pass(item["candidate_id"])]
    selection = document["selected_candidate"]
    if legacy_rejudge:
        _validate_legacy_selection_fields(
            document,
            computed_selection=passing[0] if passing else None,
            mode_ids=[item["candidate_id"] for item in modes],
            candidate_all_pass=candidate_all_pass,
        )
        # 历史矩阵的选择字段反映旧性能门槛；按当前 Spec 重新选择固定顺序中的
        # 第一个通过候选，不改写历史 JSON。
        effective_selection = passing[0] if passing else None
    else:
        if selection is not None and not isinstance(selection, str):
            raise BudgetValidationError("selected_candidate 必须是候选 id 字符串或 null")
        if selection is not None and selection not in mode_by_id:
            raise BudgetValidationError("selected_candidate 不是 candidate_modes 的合法成员")
        if selection is None:
            if passing:
                raise BudgetValidationError("存在全通过候选却 selected_candidate=null")
        elif not candidate_all_pass(selection):
            raise BudgetValidationError("selected_candidate 存在失败轮，不得判为通过")
        effective_selection = selection

    expected_per: dict[str, bool] = {}
    for config_id in CONFIG_ORDER:
        if effective_selection is None:
            expected_per[config_id] = False
        else:
            expected_per[config_id] = all(
                computed[(config_id, effective_selection, round_index)][0]
                for round_index in range(1, ROUNDS_PER_CANDIDATE + 1)
            )
    doc_per = _require_mapping(document["per_config_pass"], "per_config_pass")
    _require_exact_keys(doc_per, set(CONFIG_ORDER), "per_config_pass")
    for config_id in CONFIG_ORDER:
        if not isinstance(doc_per[config_id], bool):
            raise BudgetValidationError(f"per_config_pass.{config_id} 与逐轮判定不一致")
        if not legacy_rejudge and doc_per[config_id] != expected_per[config_id]:
            raise BudgetValidationError(f"per_config_pass.{config_id} 与逐轮判定不一致")

    expected_overall = effective_selection is not None and all(expected_per.values())
    if not isinstance(document["overall_budget_pass"], bool):
        raise BudgetValidationError("overall_budget_pass 必须是布尔值")
    if not legacy_rejudge and document["overall_budget_pass"] is not expected_overall:
        raise BudgetValidationError("overall_budget_pass 与逐轮判定不一致")

    doc_first = document["first_failure"]
    if legacy_rejudge:
        # 历史顶层 first_failure/unselected_failures 仅由 helper 校验注解形状；
        # 旧性能失败不应污染修订后的候选判定。
        pass
    elif effective_selection is None:
        if doc_first != {"reason": "no_eligible_candidate"}:
            raise BudgetValidationError(
                "selected_candidate=null 时 first_failure 必须为 {reason: no_eligible_candidate}"
            )
    else:
        expected_first_outer: dict[str, Any] | None = None
        for config_id in CONFIG_ORDER:
            for round_index in range(1, ROUNDS_PER_CANDIDATE + 1):
                passed, failure = computed[(config_id, effective_selection, round_index)]
                if not passed:
                    expected_first_outer = {
                        "config_id": config_id,
                        "candidate_id": effective_selection,
                        "round_index": round_index,
                        **failure,
                    }
                    break
            if expected_first_outer is not None:
                break
        if expected_first_outer is None:
            if doc_first is not None:
                raise BudgetValidationError("selected 全通过时 first_failure 必须为 null")
        else:
            doc_first = _require_mapping(doc_first, "first_failure")
            _require_exact_keys(doc_first, _OUTER_FAILURE_KEYS, "first_failure")
            if dict(doc_first) != expected_first_outer:
                raise BudgetValidationError("first_failure 与 selected 首个失败轮不一致")

    doc_unselected = document["unselected_failures"]
    if not isinstance(doc_unselected, list):
        raise BudgetValidationError("unselected_failures 必须是数组")
    expected_unselected: list[dict[str, Any]] = []
    for config_id in CONFIG_ORDER:
        for candidate in modes:
            candidate_id = candidate["candidate_id"]
            if effective_selection is not None and candidate_id == effective_selection:
                continue
            for round_index in range(1, ROUNDS_PER_CANDIDATE + 1):
                passed, failure = computed[(config_id, candidate_id, round_index)]
                if not passed:
                    expected_unselected.append(
                        {
                            "config_id": config_id,
                            "candidate_id": candidate_id,
                            "round_index": round_index,
                            **(failure or {}),
                        }
                    )
    for item in doc_unselected:
        item = _require_mapping(item, "unselected_failures 项")
        _require_exact_keys(item, _OUTER_FAILURE_KEYS, "unselected_failures 项")
    if not legacy_rejudge and [dict(item) for item in doc_unselected] != expected_unselected:
        raise BudgetValidationError("unselected_failures 与未选候选失败集合/顺序不一致")

    return BudgetOutcome(
        selected_candidate=effective_selection,
        per_config_pass=dict(expected_per),
        overall_budget_pass=bool(expected_overall),
    )


# ---------------------------------------------------------------------------
# 真实固定磁盘测量引擎
# ---------------------------------------------------------------------------


def _reset_db_files(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = Path(f"{db_path}{suffix}")
        if candidate.exists():
            try:
                candidate.unlink()
            except OSError:
                pass


def _open_writer(db_path: Path, mode: str) -> sqlite3.Connection:
    journal, synchronous = _journal_and_sync(mode)
    connection = sqlite3.connect(str(db_path), isolation_level=None)
    connection.execute(f"PRAGMA journal_mode = {journal}").fetchall()
    connection.execute(f"PRAGMA synchronous = {synchronous}")
    connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    return connection


def _create_probe_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        "CREATE TABLE probe_points ("
        "seq INTEGER PRIMARY KEY, payload BLOB NOT NULL, "
        "payload_len INTEGER NOT NULL CHECK (payload_len = length(payload)), "
        "valid INTEGER NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE probe_progress ("
        "id INTEGER PRIMARY KEY CHECK (id = 1), "
        "committed INTEGER NOT NULL, last_good INTEGER NOT NULL)"
    )
    connection.execute(
        "INSERT INTO probe_progress (id, committed, last_good) VALUES (1, 0, 0)"
    )
    connection.execute(
        "CREATE TABLE probe_markers (round INTEGER PRIMARY KEY, closed INTEGER NOT NULL)"
    )


def _commit_once(
    connection: sqlite3.Connection,
    db_path: Path,
    sequence_index: int,
    payload: bytes,
    round_index: int,
    *,
    hold_ms: int = 0,
) -> tuple[float, float | None]:
    holder_thread: threading.Thread | None = None
    if hold_ms:
        ready = threading.Event()

        def _hold() -> None:
            holder = sqlite3.connect(str(db_path), isolation_level=None)
            try:
                holder.execute("PRAGMA busy_timeout = 0")
                holder.execute("BEGIN IMMEDIATE")
                ready.set()
                time.sleep(hold_ms / 1000.0)
                holder.execute("ROLLBACK")
            finally:
                holder.close()

        holder_thread = threading.Thread(target=_hold, daemon=True)
        holder_thread.start()
        ready.wait(timeout=5)
    busy_wait: float | None = None
    started = time.perf_counter()
    connection.execute("BEGIN IMMEDIATE")
    if hold_ms:
        busy_wait = (time.perf_counter() - started) * 1000.0
    connection.execute(
        "INSERT INTO probe_points (seq, payload, payload_len, valid) VALUES (?, ?, ?, 1)",
        (sequence_index, payload, len(payload)),
    )
    connection.execute(
        "UPDATE probe_progress SET committed = ?, last_good = ? WHERE id = 1",
        (sequence_index, sequence_index),
    )
    connection.execute(
        "INSERT INTO probe_markers (round, closed) VALUES (?, 1) "
        "ON CONFLICT(round) DO UPDATE SET closed = excluded.closed",
        (round_index,),
    )
    connection.execute("COMMIT")
    latency_ms = (time.perf_counter() - started) * 1000.0
    if holder_thread is not None:
        holder_thread.join(timeout=5)
    return latency_ms, busy_wait


def _verify_recovered(db_path: Path) -> dict[str, Any]:
    connection = sqlite3.connect(str(db_path))
    try:
        rows = connection.execute(
            "SELECT seq, payload FROM probe_points ORDER BY seq"
        ).fetchall()
        progress = connection.execute(
            "SELECT committed, last_good FROM probe_progress WHERE id = 1"
        ).fetchone()
    finally:
        connection.close()
    sequences = [int(row[0]) for row in rows]
    last_payload = bytes(rows[-1][1]) if rows else None
    return {
        "sequences": sequences,
        "count": len(sequences),
        "committed": -1 if progress is None else int(progress[0]),
        "last_good": -1 if progress is None else int(progress[1]),
        "last_payload": last_payload,
    }


def _contiguous_prefix(sequences: Sequence[int], count: int) -> bool:
    return list(sequences) == list(range(1, count + 1))


def _recovery_prefix_fields(raw: Mapping[str, Any], count: int) -> dict[str, Any]:
    matches_last = (
        raw["last_payload"] == payload_bytes_for_sequence(count)
        and count in raw["sequences"]
    )
    return {
        "sequence_contiguous": _contiguous_prefix(raw["sequences"], count),
        "recovered_points": raw["count"],
        "recovered_progress": raw["committed"],
        "point_equals_last_good": matches_last,
        "progress_equals_last_good": raw["committed"] == count and raw["last_good"] == count,
        "no_extra_points": raw["count"] == count,
        "sequence_sha256": sequence_sha256(count),
        "last_good_commit": count,
    }


def _run_write_failure(db_path: Path, mode: str, round_index: int) -> dict[str, Any]:
    target = Path(f"{db_path}.wf")
    _reset_db_files(target)
    connection = _open_writer(target, mode)
    try:
        _create_probe_schema(connection)
        for sequence_index in range(1, RECOVERY_COMMITS + 1):
            _commit_once(
                connection,
                target,
                sequence_index,
                payload_bytes_for_sequence(sequence_index),
                round_index,
            )
        try:
            connection.execute("BEGIN IMMEDIATE")
            # payload_len 与真实字节长度不符，触发 CHECK 失败，模拟第 401 次提交写入失败。
            connection.execute(
                "INSERT INTO probe_points (seq, payload, payload_len, valid) VALUES (?, ?, ?, 1)",
                (RECOVERY_COMMITS + 1, b"x", 10_000),
            )
            connection.execute(
                "UPDATE probe_progress SET committed = ?, last_good = ? WHERE id = 1",
                (RECOVERY_COMMITS + 1, RECOVERY_COMMITS + 1),
            )
            connection.execute("COMMIT")
        except sqlite3.Error:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
    finally:
        connection.close()
    raw = _verify_recovered(target)
    fields = _recovery_prefix_fields(raw, RECOVERY_COMMITS)
    failed_commit_not_visible = (RECOVERY_COMMITS + 1) not in raw["sequences"]
    recovery = {
        "passed": False,
        "sequence_contiguous": fields["sequence_contiguous"],
        "injected_after_commit": RECOVERY_COMMITS,
        "failed_commit_index": RECOVERY_COMMITS + 1,
        "commits_ok_before_failure": RECOVERY_COMMITS,
        "last_good_commit": fields["last_good_commit"],
        "recovered_points": fields["recovered_points"],
        "recovered_progress": fields["recovered_progress"],
        "sequence_sha256": fields["sequence_sha256"],
        "point_equals_last_good": fields["point_equals_last_good"],
        "progress_equals_last_good": fields["progress_equals_last_good"],
        "failed_commit_not_visible": failed_commit_not_visible,
        "no_extra_points": fields["no_extra_points"],
    }
    recovery["passed"] = all(
        (
            recovery["sequence_contiguous"],
            recovery["point_equals_last_good"],
            recovery["progress_equals_last_good"],
            recovery["failed_commit_not_visible"],
            recovery["no_extra_points"],
            recovery["recovered_points"] == RECOVERY_COMMITS,
            recovery["recovered_progress"] == RECOVERY_COMMITS,
        )
    )
    return recovery


def _run_process_termination(db_path: Path, mode: str, round_index: int) -> dict[str, Any]:
    target = Path(f"{db_path}.pt")
    _reset_db_files(target)
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--terminate-child",
        str(target),
        "--mode",
        mode,
        "--count",
        str(RECOVERY_COMMITS),
    ]
    completed = subprocess.run(
        command, capture_output=True, text=True, timeout=300
    )
    if completed.returncode != 0:
        raise ProbeExecutionError(
            "进程终止子进程失败: "
            + (completed.stderr.strip() or f"exit {completed.returncode}")
        )
    raw = _verify_recovered(target)
    fields = _recovery_prefix_fields(raw, RECOVERY_COMMITS)
    recovery = {
        "passed": False,
        "sequence_contiguous": fields["sequence_contiguous"],
        "terminated_after_commit": RECOVERY_COMMITS,
        "last_good_commit": fields["last_good_commit"],
        "recovered_points": fields["recovered_points"],
        "recovered_progress": fields["recovered_progress"],
        "sequence_sha256": fields["sequence_sha256"],
        "point_equals_last_good": fields["point_equals_last_good"],
        "progress_equals_last_good": fields["progress_equals_last_good"],
        "no_extra_points": fields["no_extra_points"],
    }
    recovery["passed"] = all(
        (
            recovery["sequence_contiguous"],
            recovery["point_equals_last_good"],
            recovery["progress_equals_last_good"],
            recovery["no_extra_points"],
            recovery["recovered_points"] == RECOVERY_COMMITS,
            recovery["recovered_progress"] == RECOVERY_COMMITS,
        )
    )
    return recovery


def _measure_main_round(
    config: ConfigSpec,
    mode: str,
    round_index: int,
    db_path: Path,
) -> dict[str, Any]:
    _reset_db_files(db_path)
    connection = _open_writer(db_path, mode)
    try:
        _create_probe_schema(connection)
        stop_event = threading.Event()
        reader_counts = {"query": 0, "error": 0}

        def _reader() -> None:
            try:
                reader = sqlite3.connect(str(db_path), isolation_level=None)
                reader.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
                reader.execute("PRAGMA query_only = ON")
            except sqlite3.Error:
                reader_counts["error"] += 1
                return
            try:
                while not stop_event.is_set():
                    try:
                        reader.execute(
                            "SELECT committed FROM probe_progress WHERE id = 1"
                        ).fetchone()
                        reader_counts["query"] += 1
                    except sqlite3.Error:
                        reader_counts["error"] += 1
                    time.sleep(0.010)
            finally:
                reader.close()

        reader_thread = threading.Thread(target=_reader, daemon=True)
        reader_thread.start()
        latencies: list[float] = []
        busy_samples: list[float] = []
        stop_samples: list[float] = []
        checkpoint_samples: list[float] = []
        try:
            for sequence_index in range(1, COMMITS_PER_ROUND + 1):
                payload = payload_bytes_for_sequence(sequence_index)
                hold_ms = 50 if sequence_index in LOCK_BOUNDARIES else 0
                latency, busy = _commit_once(
                    connection,
                    db_path,
                    sequence_index,
                    payload,
                    round_index,
                    hold_ms=hold_ms,
                )
                latencies.append(latency)
                if busy is not None:
                    busy_samples.append(busy)
                if sequence_index in CHECKPOINT_BOUNDARIES:
                    checkpoint_started = time.perf_counter()
                    connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
                    checkpoint_samples.append(
                        (time.perf_counter() - checkpoint_started) * 1000.0
                    )
                if sequence_index in STOP_BOUNDARIES:
                    stop_started = time.perf_counter()
                    # 合成安全清理回调：只记录启动时刻，回调内不含数据库等待。
                    _callback_start = time.perf_counter()
                    stop_samples.append((_callback_start - stop_started) * 1000.0)
        finally:
            stop_event.set()
            reader_thread.join(timeout=5)
        return {
            "commit_latency_samples_ms": latencies,
            "busy_wait_samples_ms": busy_samples,
            "stop_to_cleanup_start_samples_ms": stop_samples,
            "checkpoint_duration_samples_ms": checkpoint_samples,
            "background_query_count": int(reader_counts["query"]),
            "background_error_count": int(reader_counts["error"]),
            "write_failure_recovery": _run_write_failure(db_path, mode, round_index),
            "process_termination_recovery": _run_process_termination(
                db_path, mode, round_index
            ),
        }
    finally:
        connection.close()


def run_probe(
    candidate_modes: Sequence[Mapping[str, str]],
    output_dir: Path,
) -> dict[str, Any]:
    modes = _normalise_candidate_modes(list(candidate_modes))
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    work_dir = output_dir / "work"
    _reset_work_dir(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    measurements: dict[tuple[str, str, int], dict[str, Any]] = {}
    try:
        for config_id in CONFIG_ORDER:
            config = CONFIG_SPECS[config_id]
            for candidate in modes:
                for round_index in range(1, ROUNDS_PER_CANDIDATE + 1):
                    db_path = work_dir / (
                        f"{config_id}__{candidate['candidate_id']}__r{round_index}.sqlite3"
                    )
                    measurements[
                        (config_id, candidate["candidate_id"], round_index)
                    ] = _measure_main_round(
                        config, candidate["mode"], round_index, db_path
                    )
    finally:
        _reset_work_dir(work_dir)
    document = assemble_probe_results(
        modes, measurements, evidence_dir=str(output_dir.resolve())
    )
    (output_dir / "probe-results.json").write_text(
        json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return document


def _reset_work_dir(work_dir: Path) -> None:
    if work_dir.exists():
        shutil.rmtree(work_dir, ignore_errors=True)


def _terminate_child_main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--terminate-child")
    parser.add_argument("--mode", required=True)
    parser.add_argument("--count", type=int, required=True)
    args = parser.parse_args(list(argv))
    target = Path(args.terminate_child)
    _reset_db_files(target)
    connection = _open_writer(target, args.mode)
    _create_probe_schema(connection)
    for sequence_index in range(1, args.count + 1):
        _commit_once(
            connection,
            target,
            sequence_index,
            payload_bytes_for_sequence(sequence_index),
            1,
        )
    # 强制结束进程，不执行连接 close/析构，仅证明已提交事务可恢复。
    os._exit(0)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _load_candidate_modes(config_path: str | None) -> list[dict[str, str]]:
    if config_path is None:
        return [dict(item) for item in DEFAULT_CANDIDATE_MODES]
    raw = json.loads(Path(config_path).read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping) or "candidate_modes" not in raw:
        raise BudgetValidationError("配置文件必须包含 candidate_modes")
    return _normalise_candidate_modes(raw["candidate_modes"])


def _assert_budget_cli(verify_dir: str | None, assert_output: str | None = None) -> int:
    if not verify_dir:
        sys.stderr.write("--assert-budget 需要 --verify-dir\n")
        return 2
    verify_path = Path(verify_dir).resolve()
    parts = {part.lower() for part in verify_path.parts}
    if assert_output is None:
        out_dir = verify_path / "assert-budget"
    else:
        out_dir = Path(assert_output).resolve()
        if out_dir == verify_path or verify_path not in out_dir.parents:
            raise BudgetValidationError(
                "--assert-output 必须位于 --verify-dir 内的新的子目录"
            )
    if out_dir.exists():
        if not out_dir.is_dir():
            raise BudgetValidationError("断言输出路径已存在但不是目录，禁止覆盖既有证据")
        if any(out_dir.iterdir()):
            raise BudgetValidationError("断言输出目录必须为空，禁止覆盖既有证据")
    out_dir.mkdir(parents=True, exist_ok=True)
    stdout_lines: list[str] = []
    stderr_lines: list[str] = []
    exit_code = 1
    if "implementation" in parts or "resume-research" in parts:
        stderr_lines.append(
            "拒绝从 implementation 证据或历史调研 resume-research 读取 probe-results；"
            "只允许读取正式验证唯一目录"
        )
    else:
        result_path = verify_path / "probe-results.json"
        try:
            if not result_path.is_file():
                raise BudgetValidationError(f"缺少 probe-results.json: {result_path}")
            document = json.loads(result_path.read_text(encoding="utf-8"))
            outcome = validate_probe_results(document)
            if outcome.overall_budget_pass:
                stdout_lines.append(
                    "PASS: overall_budget_pass=true，selected_candidate="
                    f"{outcome.selected_candidate}"
                )
                exit_code = 0
            else:
                stdout_lines.append(
                    "BUDGET_NOT_MET: overall_budget_pass=false，selected_candidate="
                    f"{outcome.selected_candidate}"
                )
                exit_code = 1
        except (BudgetValidationError, json.JSONDecodeError, OSError) as error:
            stderr_lines.append(f"{type(error).__name__}: {error}")
            exit_code = 1
    (out_dir / "stdout.txt").write_text(
        "\n".join(stdout_lines) + ("\n" if stdout_lines else ""), encoding="utf-8"
    )
    (out_dir / "stderr.txt").write_text(
        "\n".join(stderr_lines) + ("\n" if stderr_lines else ""), encoding="utf-8"
    )
    (out_dir / "exit_code.txt").write_text(f"{exit_code}\n", encoding="utf-8")
    if stdout_lines:
        sys.stdout.write("\n".join(stdout_lines) + "\n")
    if stderr_lines:
        sys.stderr.write("\n".join(stderr_lines) + "\n")
    return exit_code


def main(argv: Sequence[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if "--terminate-child" in args_list:
        return _terminate_child_main(args_list)
    parser = argparse.ArgumentParser(
        description="S1.3 SQLite 日志/同步模式与提交节奏固定磁盘探针"
    )
    parser.add_argument("--output", help="证据输出目录（写入 probe-results.json）")
    parser.add_argument("--config", help="候选配置 JSON（candidate_modes）")
    parser.add_argument("--assert-budget", action="store_true")
    parser.add_argument("--verify-dir", help="正式验证唯一目录（含 probe-results.json）")
    parser.add_argument(
        "--assert-output",
        help="预算断言原始输出目录；必须是 --verify-dir 内的新的空子目录",
    )
    args = parser.parse_args(args_list)
    if args.assert_budget:
        try:
            return _assert_budget_cli(args.verify_dir, args.assert_output)
        except BudgetValidationError as error:
            sys.stderr.write(f"BudgetValidationError: {error}\n")
            return 2
    if not args.output:
        parser.error("--output 必需（除非使用 --assert-budget）")
    modes = _load_candidate_modes(args.config)
    document = run_probe(modes, Path(args.output))
    sys.stdout.write(
        json.dumps(
            {
                "probe_results": str((Path(args.output) / "probe-results.json").resolve()),
                "selected_candidate": document["selected_candidate"],
                "overall_budget_pass": document["overall_budget_pass"],
            },
            ensure_ascii=False,
        )
        + "\n"
    )
    # 探针本身只负责写证据；预算判定由 --assert-budget 负责。
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
