"""全量离线测试的默认有界并发调度（``--fast`` 显式等价路径）与唯一计划分组。

本模块不另立测试清单：``build_fast_plan`` 只对 ``tools/run_tests.py`` 的默认离线计划
分组，保证每个测试模块仍恰好出现一次。执行时先串行完成编译检查和依赖核对，再以有界
并发启动其余步骤；首个失败后停止派发并等待在途任务退出。每步输出写入独立日志文件，
汇总日志按计划顺序追加到父目录，避免交错。``--serial`` 显式保留原始串行计划。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping, Sequence

from tools.run_logged import log_files, run_command, save_result

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MAX_FAST_WORKERS = 4
_POLL_INTERVAL = 0.02
_WIZARD_MODULE = "tests.integration.test_independent_configuration_wizard"
_QML_GATE = "tests.test_qml_release_gate"
_ARCHITECTURE_GATES = (
    "tests.test_architecture_dependencies",
    "tests.test_presentation_boundaries",
)
_HARDWARE_TOKENS = ("tests.hardware", "tests/hardware", "tests\\hardware")


def worker_limit() -> int:
    """并发上限：不超过 4 个 unittest 子进程，也不超过逻辑处理器数。"""
    return max(1, min(MAX_FAST_WORKERS, os.cpu_count() or 1))


def _wait_step() -> None:
    time.sleep(_POLL_INTERVAL)


def _assert_no_hardware(step) -> None:
    for argument in step.arguments:
        lowered = str(argument).casefold()
        if any(token in lowered for token in _HARDWARE_TOKENS):
            raise ValueError(f"fast 调度不允许收集硬件测试: {step.label}")


def build_fast_plan(
    serial_plan: Sequence,
    *,
    step_factory: Callable[[str, tuple[str, ...]], object],
    unit_arguments: Callable[..., tuple[str, ...]],
    gate_modules: Sequence[str],
    root_label: str,
) -> tuple:
    """从默认全量离线计划派生并发调度顺序，模块覆盖与串行计划逐项等价。

    入口显式传入步骤构造、参数格式、门禁模块与根步骤标签，避免反向导入入口模块。
    """
    plan = tuple(serial_plan)
    if len(plan) < 3:
        raise ValueError("fast 调度需要完整的默认离线计划（编译、依赖核对与测试步骤）")
    for step in plan:
        _assert_no_hardware(step)

    # 根目录模块步骤是默认离线计划中唯一带根标签的步骤，找不到即拒绝而不猜测。
    root_matches = [index for index, step in enumerate(plan) if step.label == root_label]
    if len(root_matches) != 1:
        raise ValueError("默认离线计划中未找到唯一的根目录模块步骤")
    root_index = root_matches[0]
    root_step = plan[root_index]
    root_arguments = root_step.arguments
    if (
        len(root_arguments) < 4
        or root_arguments[:2] != ("-m", "unittest")
        or root_arguments[-1] != "-v"
    ):
        raise ValueError("根目录模块步骤格式不符合 unittest 调用约定")
    modules = tuple(root_arguments[2:-1])
    gate_set = set(gate_modules)
    ordinary = [module for module in modules if module not in gate_set]
    gate_modules_in_plan = [module for module in modules if module in gate_set]
    qml = [module for module in gate_modules_in_plan if module == _QML_GATE]
    architecture = [
        module for module in gate_modules_in_plan if module in _ARCHITECTURE_GATES
    ]
    other_gates = sorted(
        module
        for module in gate_modules_in_plan
        if module not in _ARCHITECTURE_GATES and module != _QML_GATE
    )

    # 其余步骤保持原对象与原参数；priority 只做稳定重排，未匹配步骤全部留在尾部。
    remaining = [
        step for index, step in enumerate(plan) if index >= 2 and index != root_index
    ]
    priority: list = []
    wizard = next(
        (
            step
            for step in remaining
            if step.arguments == unit_arguments(_WIZARD_MODULE)
        ),
        None,
    )
    if wizard is not None:
        priority.append(wizard)
        remaining.remove(wizard)

    # 普通根模块拆成两组，模块按原顺序交错分配，避免单个长进程拖尾。
    for position, group in enumerate((ordinary[::2], ordinary[1::2])):
        if group:
            suffix = "A" if position == 0 else "B"
            priority.append(
                step_factory(f"全量离线测试（根目录普通模块 {suffix}）", unit_arguments(*group))
            )

    for position, step in enumerate(remaining):
        arguments = step.arguments
        if "tests/ui" in arguments and "discover" in arguments:
            priority.append(remaining.pop(position))
            break

    for label, group in (
        ("仓库门禁（QML 发布）", qml),
        ("仓库门禁（架构与表现层边界）", architecture),
        ("仓库门禁（其余门禁）", other_gates),
    ):
        if group:
            priority.append(step_factory(label, unit_arguments(*group)))

    # 其余步骤（接线、单元、仿真及未来新增步骤）全部保留；discover 步骤排在最后。
    discovery_tail = []
    for step in remaining:
        arguments = step.arguments
        if "discover" in arguments and (
            "tests/unit" in arguments or "tests/simulation" in arguments
        ):
            discovery_tail.append(step)
        else:
            priority.append(step)
    priority.extend(discovery_tail)

    fast_steps = (*plan[:2], *priority)
    for step in fast_steps:
        _assert_no_hardware(step)
    _assert_equivalent_coverage(plan, fast_steps)
    return fast_steps


def _plan_coverage(plan: Sequence) -> list[tuple]:
    """记录每个步骤覆盖的模块或发现命令；显式模块步骤展开到单个模块。"""
    coverage = []
    for step in plan:
        arguments = tuple(step.arguments)
        if (
            len(arguments) >= 4
            and arguments[:2] == ("-m", "unittest")
            and arguments[-1] == "-v"
            and "discover" not in arguments
        ):
            coverage.extend(("module", module) for module in arguments[2:-1])
        else:
            coverage.append(("step", arguments))
    return sorted(coverage)


def _assert_equivalent_coverage(serial_plan: Sequence, fast_steps: Sequence) -> None:
    if _plan_coverage(serial_plan) != _plan_coverage(fast_steps):
        raise ValueError("fast 调度计划与串行计划的覆盖不一致")


@dataclass
class _Running:
    index: int
    step: object
    process: subprocess.Popen
    started: float
    stdout_path: Path
    stderr_path: Path
    handles: tuple


class _LaunchFailure(Exception):
    def __init__(self, error: OSError, stdout_path: Path, stderr_path: Path):
        super().__init__(str(error))
        self.error = error
        self.stdout_path = stdout_path
        self.stderr_path = stderr_path


def _step_record(step, code: int, duration: float, output: Path | None, *,
                 stdout_path: Path | None = None,
                 stderr_path: Path | None = None) -> dict:
    record = {
        "label": step.label,
        "command": [sys.executable, *step.arguments],
        "arguments": list(step.arguments),
        "exit_code": code,
        "duration_seconds": duration,
    }
    if stdout_path is not None and stderr_path is not None:
        record["stdout_log"] = (
            stdout_path.relative_to(output).as_posix()
            if output is not None
            else str(stdout_path)
        )
        record["stderr_log"] = (
            stderr_path.relative_to(output).as_posix()
            if output is not None
            else str(stderr_path)
        )
    return record


def _start_step(index: int, step, environment: Mapping[str, str],
                project_root: Path, log_root: Path) -> _Running:
    step_directory = log_root / f"{index:02}"
    step_directory.mkdir(parents=True, exist_ok=False)
    stdout_path = step_directory / "stdout.log"
    stderr_path = step_directory / "stderr.log"
    stdout_handle = stdout_path.open("wb")
    stderr_handle = stderr_path.open("wb")
    step_environment = dict(
        environment,
        PYTHONIOENCODING="utf-8",
        PYTHONUNBUFFERED="1",
    )
    run_id = environment.get("AUTO_TEST_RUN_ID")
    if run_id:
        step_environment["AUTO_TEST_RUN_ID"] = f"{run_id}-{index:02}"
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            [sys.executable, *step.arguments],
            cwd=project_root,
            env=step_environment,
            stdout=stdout_handle,
            stderr=stderr_handle,
        )
    except OSError as error:
        message = f"无法启动 {sys.executable}: {error}\n".encode("utf-8")
        try:
            stderr_handle.write(message)
            stderr_handle.flush()
        finally:
            stdout_handle.close()
            stderr_handle.close()
        raise _LaunchFailure(error, stdout_path, stderr_path) from error
    return _Running(
        index=index,
        step=step,
        process=process,
        started=started,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
        handles=(stdout_handle, stderr_handle),
    )


def _close_handles(run: _Running) -> None:
    for handle in run.handles:
        try:
            handle.close()
        except OSError:
            pass


def _terminate_running(running: dict, records: dict, output: Path | None) -> None:
    """中断或异常时回收已启动的子进程，并保留它们真实的退出码。"""
    for run in running.values():
        if run.process.poll() is None:
            try:
                run.process.terminate()
            except OSError:
                pass
    for index, run in list(running.items()):
        code = run.process.poll()
        if code is None:
            try:
                code = run.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    run.process.kill()
                except OSError:
                    pass
                try:
                    code = run.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    code = run.process.returncode
        _close_handles(run)
        if code is None:
            code = 1
        records[index] = _step_record(
            run.step, code, time.monotonic() - run.started, output,
            stdout_path=run.stdout_path, stderr_path=run.stderr_path,
        )
    running.clear()


def _safe_console_write(stream, text: str) -> None:
    """向控制台写入，遇到当前编码无法表示的字符时替换而不是中断执行。"""
    encoding = getattr(stream, "encoding", None)
    if encoding:
        try:
            rendered = text.encode(encoding, errors="replace").decode(encoding)
        except (LookupError, UnicodeError):
            rendered = text
    else:
        rendered = text
    try:
        stream.write(rendered)
    except UnicodeEncodeError:
        buffer = getattr(stream, "buffer", None)
        if buffer is None:
            raise
        stream.flush()
        buffer.write(rendered.encode(encoding or "utf-8", errors="replace"))
    stream.flush()


def _append_logs(step, stdout_path: Path, stderr_path: Path,
                 parent_stdout, parent_stderr, *,
                 echo_console: bool) -> list[str]:
    heading = f"==> {step.label}: {' '.join(step.arguments)}"
    errors: list[str] = []
    channels = (
        ("stdout", stdout_path, parent_stdout, sys.stdout),
        ("stderr", stderr_path, parent_stderr, sys.stderr),
    )
    for name, path, parent, console in channels:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as error:
            errors.append(
                f"{name} 日志读取失败（{path.name}）: {type(error).__name__}: {error}"
            )
            continue
        if parent is not None:
            try:
                parent.write(heading + "\n")
                parent.write(text)
                if text and not text.endswith("\n"):
                    parent.write("\n")
                parent.flush()
            except (OSError, UnicodeError) as error:
                errors.append(
                    f"{name} 父日志写入失败: {type(error).__name__}: {error}"
                )
        if echo_console:
            try:
                _safe_console_write(console, text)
            except (OSError, ValueError, UnicodeError) as error:
                errors.append(
                    f"{name} 控制台输出失败: {type(error).__name__}: {error}"
                )
    return errors


def execute_fast_plan(
    plan: Sequence,
    environment: dict[str, str],
    output: Path | None,
    scope: Mapping[str, object] | None = None,
    *,
    project_root: Path = PROJECT_ROOT,
) -> int:
    """按 fast 计划执行：前两步串行，其后有界并发，失败即停止派发。"""
    started = time.monotonic()
    records: dict[int, dict] = {}
    metadata = {
        "run_id": environment["AUTO_TEST_RUN_ID"],
        "python": sys.version,
        "executable": sys.executable,
        "cwd": str(project_root),
        "scope": dict(scope) if scope is not None else {
            "mode": "custom",
            "selection": "custom",
            "modules": [],
            "note": "未声明入口范围的自定义步骤计划",
        },
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "schedule": "fast",
        "max_workers": worker_limit(),
        "steps": [],
    }
    steps = tuple(plan)
    prefix_count = min(2, len(steps))
    concurrent = list(enumerate(steps[prefix_count:], start=prefix_count))
    final_code = 0
    pending_error: BaseException | None = None

    with log_files(output) as (parent_stdout, parent_stderr):
        with tempfile.TemporaryDirectory(prefix="auto-test-fast-") as temporary:
            log_root = output / "steps" if output is not None else Path(temporary)
            workers = worker_limit()
            running: dict[int, _Running] = {}
            try:
                # 编译检查与依赖核对严格先行；失败时不启动任何并发步骤。
                for index in range(prefix_count):
                    step = steps[index]
                    heading = f"==> {step.label}: {' '.join(step.arguments)}"
                    _safe_console_write(sys.stdout, heading + "\n")
                    if output is not None:
                        parent_stdout.write(heading + "\n")
                        parent_stderr.write(heading + "\n")
                        parent_stdout.flush()
                        parent_stderr.flush()
                    step_started = time.monotonic()
                    code = run_command(
                        [sys.executable, *step.arguments],
                        project_root,
                        environment,
                        parent_stdout,
                        parent_stderr,
                    )
                    records[index] = _step_record(
                        step, code, time.monotonic() - step_started, output
                    )
                    if code != 0:
                        final_code = code
                        break
                else:
                    pending = list(concurrent)
                    failure_code: int | None = None
                    try:
                        while (pending and failure_code is None) or running:
                            if failure_code is None:
                                while pending and len(running) < workers:
                                    index, step = pending[0]
                                    heading = (
                                        f"==> {step.label}: {' '.join(step.arguments)}"
                                    )
                                    _safe_console_write(sys.stdout, heading + "\n")
                                    try:
                                        run = _start_step(
                                            index, step, environment,
                                            project_root, log_root,
                                        )
                                    except _LaunchFailure as failure:
                                        pending.pop(0)
                                        records[index] = _step_record(
                                            step, 127, 0.0, output,
                                            stdout_path=failure.stdout_path,
                                            stderr_path=failure.stderr_path,
                                        )
                                        failure_code = 127
                                        break
                                    pending.pop(0)
                                    running[index] = run
                            if not running:
                                break
                            finished = []
                            for index, run in running.items():
                                code = run.process.poll()
                                if code is not None:
                                    finished.append((index, code))
                            if not finished:
                                _wait_step()
                                continue
                            for index, code in finished:
                                run = running.pop(index)
                                _close_handles(run)
                                records[index] = _step_record(
                                    run.step, code,
                                    time.monotonic() - run.started, output,
                                    stdout_path=run.stdout_path,
                                    stderr_path=run.stderr_path,
                                )
                                if code != 0 and failure_code is None:
                                    failure_code = code
                                    # 停止派发：pending 保留但不启动，继续等待在途任务。
                        final_code = failure_code if failure_code is not None else 0
                    except KeyboardInterrupt:
                        final_code = 130
                        _terminate_running(running, records, output)
            except KeyboardInterrupt:
                final_code = 130
                _terminate_running(running, records, output)
            except BaseException as error:
                pending_error = error
                final_code = 1
                metadata["error"] = f"{type(error).__name__}: {error}"
                _terminate_running(running, records, output)

            metadata["steps"] = [records[index] for index in sorted(records)]
            # 并发步骤的完整日志在全部回收后按计划顺序写入父日志，避免交错。
            # 单步日志损坏或丢失时保留诊断与真实退出码，其他可用日志继续写入；
            # 若原本成功则降级为失败，绝不出现假绿。
            for index in sorted(records):
                if index < prefix_count:
                    continue
                record = records[index]
                step = steps[index]
                stdout_rel = record.get("stdout_log")
                stderr_rel = record.get("stderr_log")
                if not stdout_rel or not stderr_rel:
                    continue
                try:
                    errors = _append_logs(
                        step,
                        output / stdout_rel if output is not None else Path(stdout_rel),
                        output / stderr_rel if output is not None else Path(stderr_rel),
                        parent_stdout,
                        parent_stderr,
                        echo_console=output is None,
                    )
                except Exception as error:  # noqa: BLE001 - 汇总失败仍须落盘证据
                    errors = [f"日志汇总异常: {type(error).__name__}: {error}"]
                if errors:
                    record["log_errors"] = errors
                    metadata.setdefault("log_errors", []).append(
                        {"label": step.label, "errors": errors}
                    )
                    if final_code == 0:
                        final_code = 1
        if output is not None:
            save_result(output, metadata, started, final_code)
    if pending_error is not None:
        raise pending_error
    return final_code
