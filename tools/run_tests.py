"""项目测试入口：按改动面选择范围，并先跑编译检查与依赖核对。

本入口取代原先的 ``run_tests.ps1`` / ``run_tests.bat``。分层、门禁顺序和并行排除清单与
脚本一致，但规则写在 Python 里：可以被 ``tests/test_test_runner_contract.py`` 断言，
不依赖 PowerShell，也不必先手动 activate conda 环境。

```powershell
# 全量离线测试（默认使用 fast 有界并发调度）
& $env:AUTO_TEST_PYTHON tools/run_tests.py

# 保留门禁输出（独立目录 artifacts/pg05/F6/execution/<唯一编号>/）
& $env:AUTO_TEST_PYTHON tools/run_tests.py --evidence pg05/F6/execution

# 改动只涉及表现层：表现层测试 + 全部门禁
& $env:AUTO_TEST_PYTHON tools/run_tests.py --layer ui

# 表现层 + 真实后端接线
& $env:AUTO_TEST_PYTHON tools/run_tests.py --layer integration

# 开发定向（可重复 --focus；只反馈，不能替代正式验收）
& $env:AUTO_TEST_PYTHON tools/run_tests.py --focus tests.ui.test_welcome_page

# 独立复审定向（必须显式 --evidence）
& $env:AUTO_TEST_PYTHON tools/run_tests.py --review tests.ui.test_welcome_page `
    --evidence pg05/review

# 全量并行（需要 requirements-test.txt 的 pytest-xdist）
& $env:AUTO_TEST_PYTHON tools/run_tests.py --parallel

# 显式指定全量并发调度（与无开关的默认路径等价）
& $env:AUTO_TEST_PYTHON tools/run_tests.py --fast

# 显式保留原始串行全量复现/对照
& $env:AUTO_TEST_PYTHON tools/run_tests.py --serial

# 真实设备冒烟（另需 HARDWARE_SMOKE_ENABLED=1，见 hardware/smoke_gate.py）
& $env:AUTO_TEST_PYTHON tools/run_tests.py --layer hardware `
    --config hardware/smoke_config.local.json --confirm-hardware-smoke
```

步骤按顺序执行，第一个非零退出码即终止本次验证。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Sequence


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    # 直接以 ``python tools/run_tests.py`` 运行时，仓库根尚未在 sys.path 上。
    sys.path.insert(0, str(PROJECT_ROOT))

from tools import fast_scheduler
from tools.evidence_paths import evidence_path
from tools.run_logged import log_files, run_command, save_result
from infrastructure.runtime.runtime_contract import (  # noqa: E402  (需先补齐 sys.path)
    configured_python,
    python_version_supported,
    runtime_id,
)

EXIT_ENVIRONMENT_ERROR = 2
REEXEC_MARKER = "AUTO_TEST_TEST_RUNNER_REEXEC"
# UI 和接线层显式运行；全量离线通过根目录测试覆盖。
GATE_MODULES = (
    "tests.test_architecture_dependencies",
    "tests.test_presentation_boundaries",
    "tests.test_exception_taxonomy",
    "tests.test_static_quality_gate",
    "tests.test_qml_release_gate",
    "tests.test_runtime_dependency_contract",
    "tests.test_qt_widget_cleanup",
)
# Unit / Simulation 不发现门禁模块，因此测试前单独执行一次。
STATIC_PRE_CHECK_MODULES = (
    "tests.test_static_quality_gate",
    "tests.test_exception_taxonomy",
)
LAYERS = ("offline", "unit", "simulation", "ui", "integration", "hardware")
# pytest 会收集没有 __init__.py 的目录，因此硬件测试必须显式排除。
PARALLEL_EXCLUSIONS = (
    "tests/hardware",
    "tests/integration",
    "tests/test_static_quality_gate.py",
    "tests/test_exception_taxonomy.py",
)
# 全局扫描单独补跑；接线模块始终各用一个进程。
PARALLEL_SERIAL_MODULES = (
    "tests.test_static_quality_gate",
    "tests.test_exception_taxonomy",
)
MAX_PARALLEL_WORKERS = 4
OFFLINE_ROOT_LABEL = "全量离线测试（根目录模块）"
HARDWARE_DIRECTORY = "tests/hardware"
TARGETED_CATEGORIES = ("ui", "integration", "unit", "simulation")
TARGETED_SCOPE_NOTES = {
    "focus": "定向运行仅用于开发反馈，不能替代正式验收",
    "review": "定向运行仅用于独立复审，不能替代正式验收",
}
CUSTOM_SCOPE_NOTE = "手工或透传步骤，不声明正式验收范围"


@dataclass(frozen=True)
class Step:
    """一个用项目解释器运行的子步骤。"""

    label: str
    arguments: tuple[str, ...]


def unit_arguments(*modules: str) -> tuple[str, ...]:
    """构造一次显式的 unittest 调用。"""
    return ("-m", "unittest", *modules, "-v")


def discover_arguments(directory: str, top_level: bool = False) -> tuple[str, ...]:
    """构造一次 unittest 发现。

    ``top_level`` 为真时把仓库根设为顶层目录，使模块名保持 ``tests.ui.test_*``；
    没有 ``__init__.py`` 的目录（``tests/unit``、``tests/simulation``、``tests/hardware``）
    只能是发现起点，指定顶层目录会让 unittest 拒绝导入。
    """
    arguments = ["-m", "unittest", "discover", "-s", directory]
    if top_level:
        arguments += ["-t", "."]
    return (*arguments, "-p", "test_*.py", "-v")


def root_test_modules() -> tuple[str, ...]:
    """返回 ``tests/`` 根目录下的测试模块名（按名字排序）。

    全量验证按目录分进程执行：根目录的模块单独一次，子目录各自一次。这样可以在
    文件系统增删测试时自动跟上，不需要维护第二份模块清单。
    """
    tests_directory = PROJECT_ROOT / "tests"
    return tuple(
        f"tests.{path.stem}"
        for path in sorted(tests_directory.glob("test_*.py"))
    )


def _scope(
    mode: str, selection: str, modules: Sequence[str] = (), note: str = ""
) -> dict:
    scope = {"mode": mode, "selection": selection, "modules": list(modules)}
    if note:
        scope["note"] = note
    return scope


def targeted_module_plan(selected: Sequence[str]) -> tuple[tuple[Step, ...], tuple[str, ...]]:
    """验证并构造定向计划：每个模块独立进程，不附加门禁或全 UI。

    只接受确实存在的 test_*.py 完整点分名；只查文件，不导入目标。
    """
    if not selected:
        raise ValueError("--focus/--review 至少需要一个定向测试模块")
    modules = tuple(dict.fromkeys(selected))
    for module in modules:
        if not isinstance(module, str) or not module:
            raise ValueError("定向测试模块名不能为空")
        parts = module.split(".")
        if not all(part.isidentifier() for part in parts):
            raise ValueError(f"无效的定向测试模块名: {module!r}（需为完整点分模块名）")
        if len(parts) < 2 or parts[0] != "tests":
            raise ValueError(f"定向测试模块须位于 tests 下: {module}")
        if len(parts) > 2 and parts[1] not in TARGETED_CATEGORIES:
            raise ValueError(f"不在支持的离线测试范围内: {module}")
        if not parts[-1].startswith("test_"):
            raise ValueError(f"定向模块必须是 test_*.py: {module}")
        if not PROJECT_ROOT.joinpath(*parts).with_suffix(".py").is_file():
            raise ValueError(f"未知定向测试模块: {module}")
    steps = tuple(
        Step(f"定向测试（{module}）", unit_arguments(module)) for module in modules
    )
    return steps, modules


def integration_module_steps(selected: Sequence[str] = ()) -> tuple[Step, ...]:
    """接线测试按模块分进程执行，按文件顺序去重。

    同进程连续运行接线模块曾触发 Windows 原生访问冲突（``0xC0000005``）。
    独立进程隔离模块间的 Qt 状态，不把原生崩溃解释成测试通过。
    """
    directory = PROJECT_ROOT / "tests" / "integration"
    modules = tuple(
        ".".join(path.relative_to(PROJECT_ROOT).with_suffix("").parts)
        for path in sorted(directory.rglob("test_*.py"))
    )
    wanted = set(selected)
    unknown = wanted.difference(modules)
    if unknown:
        raise ValueError(f"未知接线测试模块: {', '.join(sorted(unknown))}")
    if len(wanted) > 3:
        raise ValueError("影响超过三个模块时，请运行完整接线层")
    return tuple(
        Step(f"接线测试（{module}）", unit_arguments(module))
        for module in modules
        if not wanted or module in wanted
    )


def parallel_arguments(workers: int = 0) -> tuple[str, ...]:
    """构造 pytest-xdist 的全量并行参数。"""
    worker_count = workers if workers > 0 else min(MAX_PARALLEL_WORKERS, os.cpu_count() or 1)
    arguments = ["-m", "pytest", "-n", str(worker_count), "--dist", "loadfile", "tests"]
    for exclusion in PARALLEL_EXCLUSIONS:
        arguments += ["--ignore", exclusion]
    return tuple(arguments)


def build_plan_with_scope(
    layer: str | None = None,
    unittest_arguments: Sequence[str] = (),
    parallel: bool = False,
    workers: int | None = None,
    integration_modules: Sequence[str] = (),
    focus_modules: Sequence[str] = (),
    review_modules: Sequence[str] = (),
    hardware_options: bool = False,
    passthrough: bool = False,
    fast: bool = False,
    serial: bool = False,
) -> tuple[tuple[Step, ...], dict]:
    """返回该改动面要顺序执行的步骤和实际范围元数据。

    ``layer=None`` 表示默认全量离线；显式 ``layer="offline"`` 同样进入全量离线。
    定向模式先完成全部模块验证，再返回计划，不触发默认发现或硬件入口。
    ``fast``/``serial`` 仅影响全量离线：两者互斥，且不能与分层、xdist 并行、定向、
    接线子集、硬件或透传参数混用。全量离线默认使用 fast 有界并发调度，``serial=True``
    显式复现原始串行计划。
    """
    if fast and serial:
        raise ValueError("--fast 与 --serial 不能同时使用")
    if focus_modules and review_modules:
        raise ValueError("--focus 与 --review 不能同时使用")
    base = [
        Step("编译检查", ("tools/compile_check.py", ".")),
        Step("依赖核对", ("tools/export_dependency_lock.py", "--check")),
    ]
    if focus_modules or review_modules:
        mode = "focus" if focus_modules else "review"
        selected = focus_modules if mode == "focus" else review_modules
        conflicts = []
        if layer is not None:
            conflicts.append("--layer")
        if integration_modules:
            conflicts.append("--integration-module")
        if parallel:
            conflicts.append("--parallel")
        if workers is not None:
            conflicts.append("--workers")
        if hardware_options:
            conflicts.append("硬件配置/确认")
        if unittest_arguments or passthrough:
            conflicts.append("透传参数")
        if fast:
            conflicts.append("--fast")
        if serial:
            conflicts.append("--serial")
        if conflicts:
            raise ValueError(f"--{mode} 不能与 {', '.join(conflicts)} 混用")
        targeted_steps, modules = targeted_module_plan(selected)
        return (
            (*base, *targeted_steps),
            _scope(mode, "targeted", modules, TARGETED_SCOPE_NOTES[mode]),
        )
    effective_layer = "offline" if layer is None else layer
    if fast or serial:
        flag = "--fast" if fast else "--serial"
        conflicts = []
        if effective_layer != "offline":
            conflicts.append("--layer")
        if parallel:
            conflicts.append("--parallel")
        if workers is not None:
            conflicts.append("--workers")
        if integration_modules:
            conflicts.append("--integration-module")
        if hardware_options:
            conflicts.append("硬件配置/确认")
        if unittest_arguments or passthrough:
            conflicts.append("透传参数")
        if conflicts:
            raise ValueError(
                f"{flag} 仅用于全量离线测试，不能与 {', '.join(conflicts)} 混用"
            )
    if (
        effective_layer == "offline"
        and not parallel
        and not unittest_arguments
        and not (fast or serial)
    ):
        # 默认/显式离线会进入全量测试：这些单独出现会被静默忽略的参数必须尽早失败，
        # 避免无意启动完整套件。--workers 只随 --parallel 生效，硬件配置/确认只随
        # --layer hardware 生效，透传分隔符 `--` 后必须真的带参数。
        if workers is not None:
            raise ValueError("--workers 仅用于 --parallel 并行运行，不能单独用于全量离线")
        if hardware_options:
            raise ValueError("硬件配置/确认仅用于 --layer hardware，不能用于全量离线")
        if passthrough:
            raise ValueError("透传分隔符 -- 后缺少实际参数，不能用于全量离线")
    if integration_modules and (
        effective_layer != "integration" or parallel or unittest_arguments
    ):
        raise ValueError("--integration-module 仅用于 --layer integration，不能与并行或透传参数混用")
    if unittest_arguments:
        # 保留原脚本的透传形式：追加参数替代默认发现，仍先跑编译与依赖核对。
        plan = (*base, Step("自定义测试参数", tuple(unittest_arguments)))
        return plan, _scope("custom", "custom", note=CUSTOM_SCOPE_NOTE)
    steps = list(base)
    if effective_layer in ("unit", "simulation"):
        steps.append(Step("静态质量门禁", unit_arguments(*STATIC_PRE_CHECK_MODULES)))
    if effective_layer in ("ui", "integration"):
        steps.append(Step("仓库门禁", unit_arguments(*GATE_MODULES)))
    if effective_layer == "unit":
        steps.append(Step("单元测试", discover_arguments("tests/unit")))
        scope = _scope("unit", "full")
    elif effective_layer == "simulation":
        steps.append(Step("仿真测试", discover_arguments("tests/simulation")))
        scope = _scope("simulation", "full")
    elif effective_layer == "ui":
        steps.append(Step("表现层测试", discover_arguments("tests/ui", top_level=True)))
        scope = _scope("ui", "full")
    elif effective_layer == "integration":
        steps.append(Step("表现层测试", discover_arguments("tests/ui", top_level=True)))
        steps.extend(integration_module_steps(integration_modules))
        scope = (
            _scope("integration", "subset", sorted(set(integration_modules)))
            if integration_modules
            else _scope("integration", "full")
        )
    elif effective_layer == "hardware":
        steps.append(Step("硬件冒烟", discover_arguments(HARDWARE_DIRECTORY)))
        scope = _scope("hardware", "full")
    elif parallel:
        steps.append(Step("并行离线测试", parallel_arguments(workers or 0)))
        steps.append(Step("串行补跑", unit_arguments(*PARALLEL_SERIAL_MODULES)))
        steps.extend(integration_module_steps())
        scope = _scope("parallel", "full")
    else:
        steps.append(
            Step(OFFLINE_ROOT_LABEL, unit_arguments(*root_test_modules()))
        )
        steps.append(Step("单元测试", discover_arguments("tests/unit")))
        steps.append(Step("仿真测试", discover_arguments("tests/simulation")))
        steps.append(Step("表现层测试", discover_arguments("tests/ui", top_level=True)))
        steps.extend(integration_module_steps())
        schedule = "serial" if serial else "fast"
        scope = _scope(
            "offline",
            "full",
            note=(
                "全量离线测试；默认 fast 有界并发调度，--serial 复现原始串行计划"
            ),
        )
        scope["schedule"] = schedule
        if schedule == "fast":
            steps = list(
                fast_scheduler.build_fast_plan(
                    tuple(steps),
                    step_factory=Step,
                    unit_arguments=unit_arguments,
                    gate_modules=GATE_MODULES,
                    root_label=OFFLINE_ROOT_LABEL,
                )
            )
            scope["concurrency"] = fast_scheduler.worker_limit()
    return tuple(steps), scope


def build_plan(
    layer: str | None = None,
    unittest_arguments: Sequence[str] = (),
    parallel: bool = False,
    workers: int | None = None,
    integration_modules: Sequence[str] = (),
    focus_modules: Sequence[str] = (),
    review_modules: Sequence[str] = (),
    hardware_options: bool = False,
    passthrough: bool = False,
    fast: bool = False,
    serial: bool = False,
) -> tuple[Step, ...]:
    """返回该改动面要顺序执行的步骤。"""
    plan, _ = build_plan_with_scope(
        layer=layer,
        unittest_arguments=unittest_arguments,
        parallel=parallel,
        workers=workers,
        integration_modules=integration_modules,
        focus_modules=focus_modules,
        review_modules=review_modules,
        hardware_options=hardware_options,
        passthrough=passthrough,
        fast=fast,
        serial=serial,
    )
    return plan


def conda_runtime_directories(prefix: Path) -> tuple[Path, ...]:
    """返回 conda 环境中存放原生依赖的目录。"""
    candidates = (
        prefix,
        prefix / "Library" / "mingw-w64" / "bin",
        prefix / "Library" / "usr" / "bin",
        prefix / "Library" / "bin",
        prefix / "Scripts",
        prefix / "bin",
    )
    return tuple(candidate for candidate in candidates if candidate.is_dir())


def prepend_runtime_path(environment: dict[str, str], prefix: Path) -> int:
    """把原生依赖目录前置到 ``PATH``，返回实际新增的目录数。

    conda 环境的 freetype、libpng、openssl 等 DLL 位于 ``<env>\\Library\\bin`` 等目录。
    只按绝对路径调用 python.exe 而不激活环境时这些目录不在 ``PATH`` 上：纯 Python 逻辑
    正常，但 matplotlib 渲染与 Qt 插件会在延迟加载阶段直接崩溃（退出码 0xC06D007F）。
    """
    existing = [entry for entry in (environment.get("PATH") or "").split(os.pathsep) if entry]
    known = {entry.rstrip("\\/").casefold() for entry in existing}
    added = [
        directory
        for directory in conda_runtime_directories(prefix)
        if str(directory).rstrip("\\/").casefold() not in known
    ]
    if added:
        environment["PATH"] = os.pathsep.join([str(directory) for directory in added] + existing)
    return len(added)


def reexec_with_configured_python(argv: Sequence[str]) -> int | None:
    """当前进程不是 ``.env`` 指定的解释器时，用它重新启动本入口。"""
    configured = configured_python()
    if configured is None or configured == Path(sys.executable).resolve():
        return None
    if not configured.is_file():
        print(f"AUTO_TEST_PYTHON 指向的解释器不存在: {configured}", file=sys.stderr)
        return EXIT_ENVIRONMENT_ERROR
    if os.environ.get(REEXEC_MARKER) == "1":
        print(
            f"解释器不一致: AUTO_TEST_PYTHON 为 {configured}，当前为 {sys.executable}",
            file=sys.stderr,
        )
        return EXIT_ENVIRONMENT_ERROR
    environment = dict(os.environ, **{REEXEC_MARKER: "1"})
    completed = subprocess.run(
        [str(configured), str(Path(__file__).resolve()), *argv],
        cwd=PROJECT_ROOT,
        env=environment,
    )
    return completed.returncode


def hardware_environment(
    config_path: Path | None,
    confirmed: bool,
    environment: Mapping[str, str],
) -> dict[str, str]:
    """把命令行开关翻译成测试自己会复核的环境变量，并提前跑一次门禁。"""
    from hardware.smoke_gate import HardwareSmokeGateError, load_gated_smoke_config

    if config_path is None:
        raise HardwareSmokeGateError(
            "硬件冒烟需要 --config 指定 hardware/ 下的本地配置。"
        )
    resolved = config_path if config_path.is_absolute() else PROJECT_ROOT / config_path
    prepared = dict(environment)
    prepared["HARDWARE_SMOKE_CONFIG"] = str(resolved.resolve())
    if confirmed:
        prepared["HARDWARE_SMOKE_CONFIRM"] = "1"
    # 失败立即停止，不进入测试发现；测试模块仍会各自复核。
    load_gated_smoke_config(prepared, PROJECT_ROOT)
    return prepared


def execute_plan(
    plan: Sequence[Step],
    environment: dict[str, str],
    output: Path | None,
    scope: Mapping[str, object] | None = None,
) -> int:
    """Stream both child channels directly to fresh files, including on failed steps."""
    if scope is not None and scope.get("schedule") == "fast":
        return fast_scheduler.execute_fast_plan(
            plan, environment, output, scope, project_root=PROJECT_ROOT
        )
    started = time.monotonic()
    steps = []
    metadata = {
        'run_id': environment['AUTO_TEST_RUN_ID'], 'python': sys.version,
        'executable': sys.executable, 'cwd': str(PROJECT_ROOT),
        'scope': dict(scope) if scope is not None else _scope(
            'custom', 'custom', note='未声明入口范围的自定义步骤计划'
        ),
        'started_utc': datetime.now(timezone.utc).isoformat(), 'steps': steps,
    }
    with log_files(output) as (stdout, stderr):
        result = 0
        for step in plan:
            heading = f"==> {step.label}: {' '.join(step.arguments)}"
            print(heading, flush=True)
            if output is not None:
                print(heading, file=stdout, flush=True)
                print(heading, file=stderr, flush=True)
            step_started = time.monotonic()
            result = run_command(
                [sys.executable, *step.arguments], PROJECT_ROOT, environment, stdout, stderr
            )
            steps.append({
                'label': step.label,
                'command': [sys.executable, *step.arguments],
                'arguments': step.arguments,
                'exit_code': result,
                'duration_seconds': time.monotonic() - step_started,
            })
            if result != 0:
                break
    if output is not None:
        save_result(output, metadata, started, result)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    """解析参数、准备运行时环境并顺序执行计划。"""
    raw = list(sys.argv[1:] if argv is None else argv)
    reexec_code = reexec_with_configured_python(raw)
    if reexec_code is not None:
        return reexec_code

    parser = argparse.ArgumentParser(
        description="按改动面运行测试（编译检查 + 依赖核对 + 分层测试）",
    )
    parser.add_argument(
        "--layer",
        choices=LAYERS,
        default=None,
        help="改动面（默认 offline）",
    )
    parser.add_argument(
        "--focus",
        action="append",
        default=[],
        metavar="MODULE",
        help=(
            "开发定向：可重复传入完整离线测试模块名；只跑编译、依赖核对与所列模块"
            "（不附加仓库门禁或全套 UI），仅用于开发反馈，不能替代正式验收"
        ),
    )
    parser.add_argument(
        "--review",
        action="append",
        default=[],
        metavar="MODULE",
        help=(
            "独立复审定向：可重复传入完整离线测试模块名，必须同时显式 --evidence；"
            "仅用于独立复审，不能替代正式验收"
        ),
    )
    parser.add_argument("--parallel", action="store_true", help="用 pytest-xdist 并行跑全量离线测试")
    parser.add_argument(
        "--fast",
        action="store_true",
        help="全量离线测试使用有界并发 unittest 调度（默认路径；显式传入便于核对）",
    )
    parser.add_argument(
        "--serial",
        action="store_true",
        help="显式使用原始串行全量离线调度（复现/对照）",
    )
    parser.add_argument('--evidence', metavar='GROUP', help='将门禁输出保存到 artifacts/<组>/<唯一编号>/')
    parser.add_argument(
        "--workers", type=int, default=None, help="并行 worker 数（默认按 CPU，上限 4）"
    )
    parser.add_argument(
        "--integration-module",
        action="append",
        default=[],
        metavar="MODULE",
        help="指定 1–3 个接线模块（可重复传入完整模块名；仍先运行全部门禁与 UI）",
    )
    parser.add_argument("--config", type=Path, default=None, help="硬件冒烟配置（hardware/ 下的本地文件）")
    parser.add_argument(
        "--confirm-hardware-smoke",
        action="store_true",
        help="确认设备空载且已获授权后才可传入",
    )
    parser.add_argument(
        "unittest_arguments",
        nargs=argparse.REMAINDER,
        help="透传参数，实际用法：-- -m unittest ...（仍先跑编译与依赖核对）",
    )
    arguments = parser.parse_args(raw)
    raw_remainder = list(arguments.unittest_arguments)
    passthrough_requested = bool(raw_remainder)
    if raw_remainder[:1] == ["--"]:
        raw_remainder = raw_remainder[1:]
    if arguments.review and not (
        arguments.evidence is not None and arguments.evidence.strip()
    ):
        parser.error("--review 必须显式提供非空的 --evidence GROUP")

    supported, detail = python_version_supported()
    if not supported:
        print(detail, file=sys.stderr)
        return EXIT_ENVIRONMENT_ERROR

    try:
        output = evidence_path(arguments.evidence) if arguments.evidence is not None else None
        plan, scope = build_plan_with_scope(
            layer=arguments.layer,
            unittest_arguments=raw_remainder,
            parallel=arguments.parallel,
            workers=arguments.workers,
            integration_modules=arguments.integration_module,
            focus_modules=arguments.focus,
            review_modules=arguments.review,
            hardware_options=(
                arguments.config is not None or arguments.confirm_hardware_smoke
            ),
            passthrough=passthrough_requested,
            fast=arguments.fast,
            serial=arguments.serial,
        )
    except ValueError as error:
        parser.error(str(error))

    environment = dict(os.environ)
    if arguments.layer == "hardware" and not raw_remainder:
        from hardware.smoke_gate import HardwareSmokeGateError

        try:
            environment = hardware_environment(
                arguments.config,
                arguments.confirm_hardware_smoke,
                environment,
            )
        except HardwareSmokeGateError as error:
            print(error, file=sys.stderr)
            return EXIT_ENVIRONMENT_ERROR

    environment.setdefault("AUTO_TEST_RUN_ID", runtime_id())
    added_directories = prepend_runtime_path(environment, Path(sys.executable).resolve().parent)
    print(f"Python: {Path(sys.executable).resolve()}")
    print(f"Run ID: {environment['AUTO_TEST_RUN_ID']}")
    if added_directories:
        print(f"Runtime PATH: 已前置 {added_directories} 个 conda 目录（无需预先 activate）")

    print(f"实际范围: {scope['mode']} / {scope['selection']}")
    if scope.get("schedule"):
        print(f"调度: {scope['schedule']}")
    if scope['selection'] == 'targeted':
        print("定向模块: " + ", ".join(scope['modules']))
    if scope.get('note'):
        print(f"范围说明: {scope['note']}")
    if arguments.integration_module:
        print("本步受影响模块: " + ", ".join(dict.fromkeys(arguments.integration_module)))
        print("阶段出口运行完整接线层: tools/run_tests.py --layer integration")
    return execute_plan(plan, environment, output, scope)


if __name__ == "__main__":
    raise SystemExit(main())
