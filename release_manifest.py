"""Generate a deterministic release manifest and rollback decision summary."""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from infrastructure.filesystem.paths import DEFAULT_PATHS
from infrastructure.runtime import (
    DEPENDENCY_DIRECT_FILE,
    DEPENDENCY_LOCK_FILE,
    current_runtime,
    interpreter_path,
    python_version_requirement,
    runtime_id,
    verification_commands,
)


RELEASE_FILES = (
    "launcher.py",
    DEPENDENCY_DIRECT_FILE,
    DEPENDENCY_LOCK_FILE,
    "config.default.json",
    "config.mock.json",
    "mock_data",
    # 界面运行必需的图片资源：压缩规则与预算见 docs/静态资源版本管理.md。
    "assets",
    "domain/measurement",
    "domain/configuration",
    "infrastructure/config",
    "infrastructure/persistence",
    "infrastructure",
    "domain",
    "app",
    "application",
    "instrument",
    "analysis",
    "presentation",
)
# 技术债步骤 16（2026-10-27）已清除全部兼容/回滚文件清单：旧测量根入口在步骤 4 退役，
# 五个纯再导出模块在步骤 16 退役，发布清单不再登记兼容面。
REAL_DEVICE_ACCEPTANCE_STATES = frozenset({"pending", "passed"})


def _git_commit(root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return result.stdout.strip() or None


def _existing(paths: Iterable[str], root: Path) -> list[str]:
    return [item for item in paths if (root / item).exists()]


def _file_digest(root: Path, relative: str) -> str | None:
    """锁定清单内容摘要：发布验证必须绑定同一份依赖锁定结果。"""
    path = root / relative
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_manifest(
    root: Path | None = None,
    *,
    real_device_acceptance: str = "pending",
) -> dict:
    root = Path(root) if root is not None else DEFAULT_PATHS.project_root
    if real_device_acceptance not in REAL_DEVICE_ACCEPTANCE_STATES:
        raise ValueError(
            "real_device_acceptance 必须是 pending 或 passed"
        )
    return {
        "manifest_version": "1.0",
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "git_commit": _git_commit(root),
        "python": sys.version,
        "python_requirement": python_version_requirement(),
        "interpreter": str(interpreter_path()),
        "platform": platform.platform(),
        "runtime": current_runtime(),
        "run_id": runtime_id(),
        "release_files": _existing(RELEASE_FILES, root),
        "dependencies": {
            "direct": DEPENDENCY_DIRECT_FILE,
            "lock": DEPENDENCY_LOCK_FILE,
            "lock_sha256": _file_digest(root, DEPENDENCY_LOCK_FILE),
        },
        "verification": verification_commands(),
        "real_device_acceptance": real_device_acceptance,
        "evidence": {
            "required": ["config_snapshot", "result_snapshot", "cleanup_record", "现场报告"],
            "sensitive_data_policy": "现场证据仅保存于受控归档，不提交版本库",
            "rollback_decision": "pending",
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 PA 自动测试发布/回滚清单")
    parser.add_argument("--output", type=Path, default=DEFAULT_PATHS.project_root / "release_manifest.json")
    parser.add_argument(
        "--real-device-acceptance",
        choices=sorted(REAL_DEVICE_ACCEPTANCE_STATES),
        default="pending",
        help="真实设备验收状态；只有现场证据完整后才能使用 passed",
    )
    args = parser.parse_args(argv)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(
            build_manifest(real_device_acceptance=args.real_device_acceptance),
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
