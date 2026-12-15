"""Run one command and save reproducible stdout, stderr, metadata, and exit code."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tools.evidence_paths import check_output, evidence_path


@contextmanager
def log_files(output: Path | None):
    if output is None:
        yield None, None
        return
    output = check_output(output)
    output.mkdir(parents=True, exist_ok=False)
    print(f'证据目录: {output}', flush=True)
    with (
        (output / 'stdout.log').open('x', encoding='utf-8') as stdout,
        (output / 'stderr.log').open('x', encoding='utf-8') as stderr,
    ):
        yield stdout, stderr


def run_command(command, cwd, environment, stdout, stderr) -> int:
    if stdout is not None:
        environment = dict(environment, PYTHONIOENCODING='utf-8', PYTHONUNBUFFERED='1')
    try:
        return subprocess.run(
            command, cwd=cwd, env=environment, stdout=stdout, stderr=stderr,
        ).returncode
    except KeyboardInterrupt:
        return 130
    except OSError as error:
        print(f'无法启动 {command[0]}: {error}', file=stderr or sys.stderr, flush=True)
        return 127


def save_result(output: Path, metadata: dict, started: float, code: int) -> None:
    metadata.update(
        exit_code=code,
        duration_seconds=time.monotonic() - started,
        status='interrupted' if code == 130 else ('passed' if code == 0 else 'failed'),
    )
    (output / 'metadata.json').write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + '\n', encoding='utf-8'
    )
    (output / 'exit-code.txt').write_text(f'{code}\n', encoding='utf-8')
    print(f'退出码 {code}，证据目录: {output}', flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--group', required=True, help='artifacts/ 下的证据组，例如 pg05/F7/review')
    parser.add_argument('--cwd', type=Path, default=PROJECT_ROOT, help='命令工作目录，默认仓库根')
    parser.add_argument('command', nargs=argparse.REMAINDER, help='-- 后的命令及参数')
    args = parser.parse_args(argv)
    command = list(args.command)
    if command[:1] == ['--']:
        command.pop(0)
    if not command:
        parser.error('必须在 -- 后提供命令')

    try:
        output = evidence_path(args.group)
    except (ValueError, RuntimeError, OSError) as error:
        parser.error(str(error))
    started = time.monotonic()
    started_utc = datetime.now(timezone.utc).isoformat()
    metadata = {
        'command': command,
        'cwd': str(args.cwd.resolve()),
        'started_utc': started_utc,
        'run_id': os.environ.get('AUTO_TEST_RUN_ID') or output.name,
        'wrapper_python': sys.version,
        'wrapper_executable': sys.executable,
    }
    with log_files(output) as (stdout, stderr):
        code = run_command(command, args.cwd, os.environ, stdout, stderr)
    save_result(output, metadata, started, code)
    return code


if __name__ == '__main__':
    raise SystemExit(main())
