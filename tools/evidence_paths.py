"""Local engineering evidence. Keep application data and generated logs disjoint."""

from argparse import ArgumentTypeError
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from uuid import uuid4


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def unique_name() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid4().hex[:12]


def check_output(path: Path, *, project: Path = PROJECT_ROOT) -> Path:
    """Capture tools may also use a separate directory outside the checkout."""
    path = Path(path)
    project = project.resolve()
    requested = path.absolute()
    destination = requested.resolve()
    base = project / 'artifacts'
    for candidate in (requested, destination):
        if candidate.is_relative_to(project) and base not in candidate.parents:
            raise ValueError(f'仓库内的工程证据须写到 artifacts/ 子目录: {path}')
    if requested.is_relative_to(base) and base not in destination.parents:
        raise ValueError(f'证据目录不能通过链接离开 artifacts/: {path}')
    for root in (
        project / 'runs',
        project / 'test_results',
        project / 'temp' / 'simulation_runs',
        project / 'simulation_resume',
    ):
        resolved = root.resolve()
        if destination.is_relative_to(resolved) or resolved.is_relative_to(destination):
            raise ValueError(f'证据目录与业务目录重叠: {path}')
    return destination


def evidence_path(group: str, *, project: Path = PROJECT_ROOT) -> Path:
    """Only relative groups, e.g. pg05/F6/review. Never use a caller's run ID as a path."""
    parts = group.replace('\\', '/').split('/')
    if any(
        not part or part in {'.', '..'} or part.endswith((' ', '.')) or PureWindowsPath(part).is_reserved()
        or any(c in '<>:"|?*' or ord(c) < 32 for c in part)
        for part in parts
    ):
        raise ValueError('证据组须是 artifacts/ 下的相对目录，例如 pg05/F6/execution')
    return check_output(project / 'artifacts' / Path(*parts) / unique_name(), project=project)


def output_argument(value: str) -> Path:
    """Validate explicit --output before a capture tool creates files or launches Qt."""
    try:
        return check_output(Path(value))
    except (ValueError, RuntimeError, OSError) as error:
        raise ArgumentTypeError(str(error)) from error
