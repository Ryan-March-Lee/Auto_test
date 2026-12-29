r"""门禁：异常写法、输出、旧模块导入、动态设备路由与运行流程入口。

本文件是静态质量门禁的契约测试，覆盖七类静态问题：

1. **裸 ``except``**：生产代码一处都不允许，必须写明捕获类型。
2. **静默宽泛捕获**：``except Exception`` / ``except BaseException`` 的处理器不得只有
   ``pass`` / ``...``；失败必须被记录、降级或重新抛出。
3. **宽泛捕获基线**：存量宽泛捕获按“文件 + 所在作用域”精确冻结（只减不增）。每个位置
   都有稳定身份，删掉一处再在别的函数里新增一处不会因为处数相同而蒙混过关。
4. **生产 ``print``**：正式运行包不向标准输出打印，诊断走日志或事件。
5. **旧模块导入**：生产代码不得导入已删除的旧入口；第一方模块路径必须真实存在。
6. **动态设备路由**：不得按运行时名字访问设备能力（``getattr(<设备>, <变量>)``）、
   不得 ``getattr(<设备>, <名字>)(...)`` 立即转发、不得保存后调用设备方法、不得对设备
   对象 ``setattr``。
7. **旧运行流程入口与最终化链**：独立“连接仪器”按钮与 ``request_connect`` 链不得回到
   生产代码；最终化、提交、补偿与阶段结算的直接调用关系必须保持，未开始运行的撤销和
   阶段端口结算必须继续走唯一守卫，事务入口只允许由主窗口调用。

验证方式：

```powershell
    $python = (Get-Content .env -Encoding UTF8 | ForEach-Object {
        $line = $_.Trim()
        if (-not $line -or $line.StartsWith('#') -or -not $line.Contains('=')) { return }
        $key, $value = $line.Split('=', 2)
        if ($key.Trim() -ceq 'AUTO_TEST_PYTHON') { $value.Trim().Trim('"').Trim("'") }
    } | Select-Object -First 1)
    if (-not (Test-Path -LiteralPath $python)) { throw "Configured Python interpreter not found: $python" }
    & $python -m unittest tests.test_static_quality_gate -v
```
"""

import ast
import re
import unittest
from pathlib import Path

from tests.support.architecture_imports import dynamic_import_targets
from tests.support.run_flow_contract import (
    COORDINATOR_FINALIZATION_ENTRY_NAMES,
    FINALIZATION_TRANSACTION_ENTRY_NAMES,
    MEASUREMENT_SESSION_ENTRY_NAMES,
    SINGLE_FINALIZATION_ENTRY_NAMES,
    WINDOW_FINALIZATION_ENTRY_NAMES,
    call_sites,
    missing_contract_items,
    parse_source,
    retired_run_flow_sites,
)


ROOT = Path(__file__).parents[1]

# 正式运行时包：异常写法与输出都受门禁约束。
RUNTIME_PACKAGES = (
    "app",
    "application",
    "domain",
    "infrastructure",
    "instrument",
    "presentation",
)
# 额外的第一方包：只参与异常写法/导入检查（分析层可打印报告）。
EXTRA_PACKAGES = ("analysis",)
# 根目录正式入口脚本：CLI 输出用 print 是它的接口，因此不参与 print 门禁。
ROOT_MODULES = ("launcher.py", "release_manifest.py")

# 宽泛捕获的存量基线：文件 -> 站点身份元组，必须与代码严格相等（只减不增）。
#
# 站点身份是 ``<作用域>#<该作用域内的序号>``（模块级作用域写作 ``<module>``），例如
# ``SafetyCleanupAdapter.cleanup#2``。它只随“把处理器换到另一个函数”或“在同一函数里
# 增删处理器”变化，不随行号移动变化：既不会因为整文件挪动而失效，也不会允许在别的
# 函数里新增一处宽泛捕获来顶替被删除的一处。
#
# 允许存在的三类边界：
#   - 清理聚合：无论设备抛出什么异常都要继续执行后续安全动作，最后一次性上报；
#   - 边界翻译：把第三方库异常翻译成本项目的分类异常，并保留原始异常链；
#   - 尽力记录：失败进入日志/阶段状态/事件，不改变原始返回值或异常。
# hardware/、format_convert/ 与 tools/ 不属于正式测量链路。
BROAD_CATCH_BASELINE = {
    # 后台线程是 GUI 的隔离边界：普通异常原样交给错误回调，BaseException 不捕获。
    "presentation/qt/background_task.py": (
        "_TaskThread.run#1",
    ),
    # 边界翻译 / 尽力记录（装配与运行记录）
    "app/gui_runtime.py": (
        "_close_owned_measurement_port#1",
        "create_cable_loss_measurement#1",
        "create_driver_mapping_measurement#1",
        "create_amplifier_measurement#1",
    ),
    "app/simulation_runtime.py": (
        # 创建运行、写标记、登记 manifest 是一次事务：任一失败都补偿撤销本次新建且
        # 尚未开始的运行，再抛出原始异常；补偿自身失败只记录。
        "prepare_simulated_run#1",
        "_discard_created_run#1",
    ),
    "application/measurements/amplifier_test.py": (
        "AmplifierMeasurementUseCase.measure_all_frequencies#1",
        "AmplifierMeasurementUseCase._save_partial#1",
        "AmplifierMeasurementUseCase._try_record#1",
        # 与线损/驱动映射同一类边界：阶段文件已提交后的运行记账失败要翻译成
        # StageResultNotRecorded；交付产物失败只记录日志，不改变正式结果。
        "AmplifierMeasurementUseCase._save_stage_result#1",
        "AmplifierMeasurementUseCase._generate_stage_artifacts#1",
    ),
    "application/measurements/amplifier_recovery.py": (
        # 恢复进度观察者（页面/日志回调）可能抛出任意异常；只记录，不能让通知
        # 失败替换测量、取消或清理主异常。
        "AmplifierRecoveryCoordinator._event#1",
    ),
    "application/measurements/cable_loss.py": (
        "CableLossUseCase.measure_all_frequencies#1",
        "CableLossUseCase.continue_to_step2#1",
        # 意外保存失败必须附加到取消主异常，不能静默或覆盖取消。
        "CableLossUseCase._save_partial#1",
        "CableLossUseCase._try_record#1",
        "CableLossUseCase._save#1",
    ),
    "application/measurements/cleanup.py": (
        # 未知清理异常保留主异常并附加诊断；无主异常时原样抛出。
        # 局部安全动作附加到主异常，无主异常时原样抛出。
        "finish_action#1",
        "finish_cleanup#1",
    ),
    "application/measurements/driver_mapping.py": (
        "DriverPowerMappingUseCase.measure_all_frequencies#1",
        "DriverPowerMappingUseCase._save_partial#1",
        # 搜索失败后尽力保留探测轨迹；持久化异常不得掩盖原始测量失败。
        "DriverPowerMappingUseCase._save_failure_diagnostics#1",
        "DriverPowerMappingUseCase._try_record#1",
        "DriverPowerMappingUseCase._save#1",
    ),
    "application/measurements/service_base.py": (
        # 未知清理异常记录到服务事实后原样抛出；总清理保留主异常。
        "_Service._cleanup#1",
    ),
    "application/measurements/amplifier_service.py": (
        "AmplifierMeasurementService._finish_action#1",
    ),
    "application/run_service.py": (
        "create_run_snapshot#1",
        "_discard_created_run#1",
        "ensure_domain_snapshot_is_intact#1",
    ),
    "application/run_stages.py": (
        "RunStageRecorder.complete#1",
        # 终态记账是恢复边界：任何端口/提交异常都必须转换为带原始原因和
        # pending_recovery/manual_review 的结构化事实，不能覆盖测量主异常。
        "RunStageRecorder._record_terminal#1",
        "RunStageRecorder._record_terminal#2",
        "RunStageRecorder._record_terminal#3",
        "RunStageRecorder._record_terminal#4",
        "RunStageRecorder.retry_terminal#1",
        "RunStageRecorder.retry_terminal#2",
        "RunStageRecorder.retry_terminal#3",
        "RunStageRecorder._discard_quietly#1",
    ),
    "infrastructure/filesystem/atomic_json.py": (
        "_discard_temporary_file#1",
    ),
    "infrastructure/persistence/json_result_repository.py": (
        "save_json_result#1",
        "write_run_snapshot#1",
        "save_measurement_result#1",
    ),
    "infrastructure/persistence/result_repository.py": (
        "FileMeasurementResultRepository.save#1",
    ),
    "infrastructure/persistence/stage_result_repository.py": (
        "FileStageResultRepository._discard#1",
    ),
    "infrastructure/persistence/run_directory.py": (
        "create_empty_run#1",
    ),
    "infrastructure/persistence/run_repository.py": (
        "RunRepository._create_run#1",
    ),
    # 清理聚合（安全动作必须全部尝试后统一上报）
    "instrument/action/context.py": (
        "ActionBase._call#1",
        "ActionBase._emit#1",
    ),
    "instrument/flow/cleanup.py": (
        "SafetyCleanupAdapter.cleanup.rf_off#1",
        "SafetyCleanupAdapter.cleanup.power_off#1",
        "SafetyCleanupAdapter.cleanup.close#1",
    ),
    "instrument/flow/safety_shutdown_flow.py": (
        "SafetyShutdownFlow.run#1",
        "SafetyShutdownFlow.run#2",
        "SafetyShutdownFlow.run#3",
    ),
    "instrument/power_control.py": (
        # 上电失败与取消路径都要先逆序关闭已成功通道，再保留原始失败/取消。
        "PowerController.power_on#1",
        "PowerController._cancellation_guard#1",
        "PowerController._shutdown#1",
    ),
    "instrument/session.py": (
        "ManagedInstrumentSession.connect#1",
        "ManagedInstrumentSession.connect#2",
        "ManagedInstrumentSession.prepare#1",
        "ManagedInstrumentSession.prepare#2",
        "ManagedInstrumentSession.power_on#1",
        "ManagedInstrumentSession.power_on#2",
        "ManagedInstrumentSession.power_off#1",
        "ManagedInstrumentSession.close.close_owned#1",
    ),
    # 边界翻译（VISA/SCPI 第三方异常、装配失败后的资源释放、仿真替身）
    "instrument/measurement_adapter.py": (
        "PortMeasurementAdapter.end_stage#1",
        "PortMeasurementAdapter.close_all#1",
        "PortMeasurementAdapter.close_all#2",
    ),
    "instrument/measurement_factory.py": (
        "_ConfiguredPowerSupply.close#1",
        "_create_hardware_measurement_port#1",
        "_create_hardware_measurement_port#2",
        "_create_hardware_measurement_port#3",
    ),
    "instrument/transport/visa_transport.py": (
        "VisaScpiTransport.__init__#1",
        "VisaScpiTransport.write#1",
        "VisaScpiTransport.set_timeout_s#1",
        "VisaScpiTransport.query#1",
        "VisaScpiTransport.close#1",
    ),
    # 表现层：错误必须经由状态、对话框或日志呈现给用户
    "presentation/qt/instrument_port_lifecycle.py": (
        "close_instrument_port#1",
        "close_instrument_port#2",
        "settle_instrument_stage#1",
    ),
    "presentation/qt/configuration_editing.py": (
        "ConfigurationEditingController.load_configuration#1",
        "ConfigurationEditingController._load_configuration_port#1",
        "ConfigurationEditingController.apply_run_configuration#1",
        "ConfigurationEditingController.save_configuration#1",
    ),
    "presentation/qt/application_coordinator.py": (
        "ApplicationCoordinator._run_cleanup_safely#1",
    ),
    "presentation/qt/simulation_session.py": (
        # 端口接管后的发布是单一事务：页面回调失败必须整体回滚。
        "SimulationSession.commit#1",
    ),
    "presentation/qt/run_finalization.py": (
        "RunFinalizationTransaction.load_prepared_run#1",
        "RunFinalizationTransaction._freeze_pending_run#1",
        "RunFinalizationTransaction._compensate_pending_run#1",
    ),
    "presentation/qt/instrument_worker_manager.py": (
        "InstrumentWorkerManager.prepare_connection#1",
        "InstrumentWorkerManager.start_connection#1",
        "InstrumentWorkerManager.start_connection#2",
        "InstrumentWorkerManager.start_recovery#1",
    ),
    "presentation/qt/measurement_controller.py": (
        "MeasurementController._start#1",
        "MeasurementController._request_stop#1",
        "MeasurementController.continue_cable_loss_stage2#1",
    ),
    "presentation/qt/controller_binding.py": (
        "PageControllerBindingMixin.bind_controller#1",
        "PageControllerBindingMixin.close#1",
        "PageControllerBindingMixin._disconnect_controller_signals#1",
    ),
    "presentation/qt/plot_figure.py": (
        "PlotFigure.update_plot#1",
    ),
    # Qt 的关闭事件不能传播清理异常：记录原始异常并拒绝关闭；提示失败也不能放行。
    "presentation/qt/window_close.py": (
        "WindowShutdown.__call__#1",
        "WindowShutdown.__call__#2",
        "WindowCloseBinding.requestClose#1",
    ),
    "presentation/qt/workers.py": (
        "InstrumentWorker._close_own_port#1",
        "InstrumentWorker.run#1",
        "InstrumentRecoveryWorker._close_connected_port#1",
        "InstrumentRecoveryWorker.run#1",
        "CableLossWorker.run#1",
        "CableLossWorker.run#2",
        "DriverMappingWorker._run_measurement#1",
        "DriverMappingWorker._run_measurement#2",
        "AmplifierWorker.run#1",
        "AmplifierWorker.run#2",
    ),
    # CLI 启动器的边界处理（解释器、依赖、配置、GUI 启动）
    "launcher.py": (
        "list_runs#1",
        "check_packages#1",
        "launch_gui#1",
        "main#1",
        "main#2",
    ),
    # GUI 启动恢复是尽力边界：失败必须带上下文记录且不阻断配置编辑器启动。
    "app/qt_composition.py": (
        "build_gui_data_service#1",
    ),
}


# 打印门禁只约束正式运行包；launcher/release_manifest/analysis 等入口脚本有自己的输出契约。
PRINT_FORBIDDEN_PACKAGES = RUNTIME_PACKAGES

# 设备对象命名线索：这些线索出现即视为设备/仪器对象（区分大小写无关的子串匹配）。
DEVICE_OBJECT_HINTS = (
    "inst_ctrl",
    "instrument",
    "signal_gen",
    "signal_generator",
    "spectrum",
    "power_supply",
)
# 通用段名：只有整段名字恰好是这些词时才视为设备对象，避免 ``driver_plot_widget``
# 这类控件名被误判成设备。
DEVICE_OBJECT_TOKENS = frozenset({"device", "driver", "dut", "instrument", "session"})

# 按名字访问设备能力唯一允许的边界：能力检查函数需要按名字探测设备能力，并在缺失时
# 抛出 ``InstrumentCapabilityError``（构造阶段失败，而不是硬件动作中途 AttributeError）。
# 新增条目等于新增一处“按名字访问设备”，必须在评审中说明理由；集合必须与代码严格相等。
DYNAMIC_ROUTING_BOUNDARIES = frozenset(
    {
        ("application/ports/measurement_instrument.py", "require_measurement_capabilities"),
    }
)


def _tree(path):
    return parse_source(path)


def _package_sources(*packages):
    sources = []
    for package in packages:
        sources.extend(sorted((ROOT / package).rglob("*.py")))
    return sources


def _production_sources():
    return _package_sources(*RUNTIME_PACKAGES, *EXTRA_PACKAGES) + [
        ROOT / name for name in ROOT_MODULES
    ]


def _relative(path):
    return path.relative_to(ROOT).as_posix()


def _retired_symbol_scan_files():
    """退役符号检查面：第一方包、tests 与根入口脚本。"""
    for root in RETIRED_CONFIGURATION_SCAN_ROOTS:
        path = ROOT / root
        if path.is_file():
            yield path
            continue
        yield from sorted(path.rglob("*.py"))


def _bound_names(tree):
    """AST 里的定义/绑定名：def/class 名、赋值目标、参数与 import alias（含 asname）。

    字符串、注释与文档字符串不是 AST 绑定，因此不计入。
    """
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name)
                if alias.asname:
                    names.add(alias.asname)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    names.add(alias.name)
                if alias.asname:
                    names.add(alias.asname)
    return names


def _attribute_names(tree):
    return {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}


def _qualified_reference(node):
    """把 ``domain.configuration.models`` / ``cm`` 这类引用还原成点号名。"""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _qualified_reference(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _configuration_model_import_aliases(tree):
    """``import domain.configuration.models [as cm]`` 绑定的模块引用名。"""
    aliases = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == RETIRED_CONFIGURATION_MODEL_MODULE:
                    aliases.add(alias.asname or alias.name)
    return aliases


def _configuration_model_import_violations(tree, relative):
    """从 ``domain.configuration.models`` 导入退役受限符号的违规站点。"""
    violations = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and (node.module or "") == RETIRED_CONFIGURATION_MODEL_MODULE
        ):
            for alias in node.names:
                if alias.name in RETIRED_CONFIGURATION_MODEL_SYMBOLS:
                    violations.append(f"{relative}:{node.lineno} imports {alias.name}")
    aliases = _configuration_model_import_aliases(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        if node.attr not in RETIRED_CONFIGURATION_MODEL_SYMBOLS:
            continue
        base = _qualified_reference(node.value)
        if node.attr == "legacy_power_supply" or base in aliases:
            violations.append(f"{relative}:{node.lineno} accesses {base}.{node.attr}")
    return violations


def _models_module_imports_os(tree):
    return any(
        alias.name == "os"
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    )


def _is_broad_handler(node):
    """处理器是否捕获 ``Exception`` / ``BaseException``（含元组形式）。"""
    if not isinstance(node, ast.ExceptHandler) or node.type is None:
        return False
    names = []
    if isinstance(node.type, ast.Tuple):
        names = [element.id for element in node.type.elts if isinstance(element, ast.Name)]
    elif isinstance(node.type, ast.Name):
        names = [node.type.id]
    return bool({"Exception", "BaseException"} & set(names))


def _broad_catches(tree):
    """返回 ``except Exception`` / ``except BaseException`` / ``except (…)`` 处理器。"""
    return [node for node in ast.walk(tree) if _is_broad_handler(node)]


def _bare_catches(tree):
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ExceptHandler) and node.type is None
    ]


def _scope_bodies(tree):
    """按作用域产出 ``(作用域名, 该作用域自身的节点)``，不进入嵌套函数/类。

    作用域名用 ``类.函数`` 表示（方法内的嵌套函数为 ``类.方法.内层函数``），模块级
    作用域名是 ``<module>``。外层作用域先于内层出现，每个节点的归属唯一，因此同一个
    处理器不会被统计两次。
    """
    results = []

    def collect(node, scope):
        nodes = []
        nested = []

        def walk(current):
            nodes.append(current)
            for child in ast.iter_child_nodes(current):
                if isinstance(
                    child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                ):
                    name = f"{scope}.{child.name}" if scope != "<module>" else child.name
                    nested.append((child, name))
                    continue
                walk(child)

        walk(node)
        results.append((scope, nodes))
        for child, child_scope in nested:
            collect(child, child_scope)

    collect(tree, "<module>")
    return results


def broad_catch_sites(tree):
    """返回宽泛捕获的站点身份元组，元素形如 ``<作用域>#<序号>``，按源代码顺序。"""
    sites = []
    for scope, nodes in _scope_bodies(tree):
        ordinal = 0
        for node in nodes:
            if _is_broad_handler(node):
                ordinal += 1
                sites.append(f"{scope}#{ordinal}")
    return tuple(sites)


def _is_silent(handler):
    """处理器是否只有 ``pass`` / ``...`` / ``continue``，即静默吞掉失败。"""
    for statement in handler.body:
        if isinstance(statement, ast.Pass):
            continue
        if isinstance(statement, ast.Continue):
            continue
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant):
            continue
        return False
    return bool(handler.body)


def _printed_calls(tree):
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "print"
    ]


def _first_party_roots():
    excluded = {
        ".git",
        ".idea",
        "__pycache__",
        "docs",
        "logs",
        "test_results",
        "baseline",
        "assets",
    }
    roots = set()
    for entry in ROOT.iterdir():
        if entry.name in excluded:
            continue
        if entry.is_dir() and (entry / "__init__.py").is_file():
            roots.add(entry.name)
        elif entry.is_file() and entry.suffix == ".py":
            roots.add(entry.stem)
    return roots


def _module_exists(module):
    parts = module.split(".")
    if (ROOT.joinpath(*parts).with_suffix(".py")).is_file():
        return True
    return ROOT.joinpath(*parts, "__init__.py").is_file()


def _absolute_import_names(tree, path=None):
    """返回全部导入的模块名，用于旧模块登记表检查。

    覆盖 ``from 包 import 子模块``、相对导入和字面量动态导入，避免退役模块换个
    import 形状就绕过登记表；``path`` 用于解析相对导入和动态导入的包上下文。
    """
    names = []
    package_parts = [] if path is None else list(path.relative_to(ROOT).parent.parts)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                if path is None:
                    continue
                base = package_parts[: len(package_parts) - (node.level - 1)]
                module = ".".join([*base, module]) if module else ".".join(base)
            if module:
                names.append(module)
            names.extend(
                f"{module}.{alias.name}" if module else alias.name
                for alias in node.names
            )
    if path is not None:
        names.extend(dynamic_import_targets(tree, path))
    return names


def _first_party_imports(tree, path=None):
    """返回第一方模块名：绝对导入按实际存在的包根筛选，相对导入按文件位置解析。"""
    roots = _first_party_roots()
    absolute = []
    relative = []
    package_parts = [] if path is None else list(path.relative_to(ROOT).parent.parts)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            absolute.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.module:
            # ``from . import x`` 的 x 可能是模块也可能是名字，交给包内登记表检查。
            continue
        elif isinstance(node, ast.ImportFrom) and node.level:
            base = package_parts[: len(package_parts) - (node.level - 1)]
            relative.append(".".join([*base, node.module]))
        elif isinstance(node, ast.ImportFrom):
            absolute.append(node.module)
    return [
        module for module in absolute if module.split(".")[0] in roots
    ] + relative


# 已退役的旧入口模块名：删除后不得重新引入。
RETIRED_MODULE_NAMES = frozenset(
    {
        "cable_loss_measurement",
        "driver_power_mapping",
        "amplifier_measurement",
        "app.legacy_amplifier_measurement",
        "domain.configuration.models",
        "config_io",
        "config_models",
        "config_validation",
        "infrastructure.config.legacy_conversion",
        "result_reading",
        "application.dto.legacy_result_adapter",
        "domain.result_reading",
        "application.ports.result_history",
        "infrastructure.persistence.result_history_repository",
        "result_storage",
        "instrument.legacy_control",
        "instrument.power_roles",
        "presentation.qt.configuration_authoring",
        "measurement_calculations",
        "measurement_lifecycle",
        "measurement_services",
        "application.measurements.services",
        "app_logging",
        "project_paths",
        "legacy_config_conversion",
        "enhanced_main_gui",
        "llm",
        "web_search_tools",
        "instrument_control",
        "data_visualization",
        "connection_diagrams",
        "persistence",
    }
)

# S1.2 退役的 1.0 schema 读取符号：在整个第一方代码面上按定义/绑定零出现。
# 字符串、注释与文档字符串不参与这些判定。
RETIRED_CONFIGURATION_SYMBOLS = frozenset(
    {
        "LEGACY_SCHEMA_VERSION",
        "PowerChannelPlan",
        "_channel_plans",
        "_channel_mappings",
        "_has_legacy_power_fields",
        "_mapping_uses_legacy_power_fields",
        "_is_legacy_plan",
        "_is_legacy_mapping",
        "_is_legacy_configuration",
        "_is_legacy_power_snapshot",
        "_validate_channels",
        "_validate_mappings",
        "_validate_channel_routing",
        "_first_mapping",
    }
)
# 只按 ``Attribute.attr`` 判定的退役属性名（方法/字段访问）。
RETIRED_CONFIGURATION_ATTRIBUTES = frozenset({"from_instrument_slot"})
# 同名但语义受限的符号：只判 ``domain/configuration/models.py`` 内的定义/赋值、
# 从该模块导入的 alias，以及 ``legacy_power_supply`` 的属性访问。
RETIRED_CONFIGURATION_MODEL_SYMBOLS = frozenset({"PathLike", "legacy_power_supply"})
RETIRED_CONFIGURATION_MODEL_MODULE = "domain.configuration.models"
# 退役符号检查的文件面：第一方生产包、tests 与根入口脚本。
RETIRED_CONFIGURATION_SCAN_ROOTS = (
    "domain",
    "application",
    "infrastructure",
    "presentation",
    "app",
    "instrument",
    "tests",
    "launcher.py",
)
# 同名符号的明确豁免：这些文件里的同名符号是另一种语义，检查面不覆盖或显式排除。
# 断言它们仍存在，避免豁免清单在代码漂移后悄悄失效。
RETIRED_SYMBOL_SCOPE_EXCLUSIONS = (
    ("domain/configuration/rules.py", "PathLike", "binding"),
    ("infrastructure/filesystem/paths.py", "PathLike", "binding"),
    ("domain/models.py", "legacy_power_supply", "parameter"),
    ("domain/models.py", "_legacy_power_supply", "definition"),
)

# 最终化与失败补偿的调用链基线：文件 -> 必须存在的定义、导入与直接调用。
# - 未开始运行只能经 ``application.run_service.discard_unstarted_run`` 撤销，协调器
#   不得直接删除运行目录；
# - 阶段成功复用只经 ``end_stage`` 结算，异常阶段必须关闭端口；
# - 最终化入口与补偿步骤保持在同一事务里，不能被第二个提交入口绕过。
#
# 只冻结“谁直接调用谁”，不做控制流推理：方法仍在、但事务链断开是本门禁要拦的回归。
# 入口名称集合与 AST 辅助函数单源在 ``tests/support/run_flow_contract.py``。
FINALIZATION_COMPENSATION_CHAIN = {
    "application/run_service.py": {
        "definitions": ("discard_unstarted_run",),
    },
    "presentation/qt/application_coordinator.py": {
        "definitions": COORDINATOR_FINALIZATION_ENTRY_NAMES,
        "calls": (
            ("finalize_configuration", "finalize_configuration"),
            ("commit_finalization", "commit_finalization"),
            ("fail_finalization", "fail_finalization"),
            ("cancel_finalization", "cancel_finalization"),
            ("_compensate_pending_run", "_compensate_pending_run"),
        ),
    },
    "presentation/qt/measurement_session.py": {
        "definitions": MEASUREMENT_SESSION_ENTRY_NAMES,
        "calls": (
            ("release_port_after_measurement", "settle_current_port"),
            ("release_port_after_measurement", "release_instrument_port"),
            ("release_port_after_measurement", "_set_state"),
        ),
    },
    "presentation/qt/run_finalization.py": {
        "definitions": FINALIZATION_TRANSACTION_ENTRY_NAMES,
        "imports": (("application.run_service", "discard_unstarted_run"),),
        "calls": (
            ("finalize_configuration", "prepare_pending_run"),
            ("finalize_configuration", "_start_connection_worker"),
            ("prepare_pending_run", "_save_configuration_for_finalize"),
            ("prepare_pending_run", "_release_previous_port_for_finalize"),
            ("prepare_pending_run", "_freeze_pending_run"),
            ("_freeze_pending_run", "prepare"),
            ("reconnect_current_run", "_start_connection_worker"),
            ("commit_finalization", "accept_instrument_controller"),
            ("_abort_finalization", "has_unadopted_ports"),
            ("_abort_finalization", "_compensate_pending_run"),
            ("_compensate_pending_run", "_discard_pending_run"),
            ("_discard_pending_run", "discard_unstarted_run"),
        ),
    },
    "presentation/qt/instrument_port_lifecycle.py": {
        "definitions": ("settle_instrument_stage", "settle_current_port"),
        "calls": (
            ("settle_current_port", "settle_instrument_stage"),
            ("settle_instrument_stage", "end_stage"),
        ),
    },
    "presentation/qt/instrument_worker_manager.py": {
        "definitions": ("start_connection", "cleanup_connection", "start_recovery", "stop"),
        "calls": (
            ("cleanup_connection", "adopt_worker_port"),
            ("cleanup_connection", "_close_handoff_port"),
            ("cleanup_connection", "cleanup"),
            ("cleanup_connection", "disconnect"),
            ("cleanup_connection", "deleteLater"),
            ("stop", "cleanup_connection"),
        ),
    },
    "instrument/ports.py": {"definitions": ("end_stage",)},
    "instrument/session.py": {"definitions": ("end_stage",)},
    "instrument/measurement_adapter.py": {"definitions": ("end_stage",)},
}


def _retired_module_names():
    """旧入口已删除：模块名在这里冻结，避免重新引入。"""
    return RETIRED_MODULE_NAMES


def _retired_imports(modules, retired):
    return [
        module
        for module in modules
        if any(module == name or module.startswith(name + ".") for name in retired)
    ]


def _dotted_name(node):
    """把 ``self.inst_ctrl`` 之类的表达式还原成小写点号名，供设备对象匹配。"""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr.lower())
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id.lower())
    return ".".join(reversed(parts))


def _matches_device(name):
    """``name`` 是否像设备对象：``self.inst_ctrl``、``self._driver``、``session``。

    线索（``instrument`` 等）按子串匹配；通用段名（``driver`` 等）只有整段等于该词时
    才算设备，避免把 ``driver_plot_widget``、``report`` 之类的控件名误判成设备。
    """
    if not name:
        return False
    normalized = name.lower()
    if any(hint in normalized for hint in DEVICE_OBJECT_HINTS):
        return True
    last_segment = re.split(r"\.", normalized)[-1].strip("_")
    return last_segment in DEVICE_OBJECT_TOKENS


def _device_aliases(nodes):
    """收集“设备对象别名”：``alias = <设备表达式>`` 之后 ``alias`` 也算设备对象。"""
    aliases = set()
    for node in nodes:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, (ast.Name, ast.Attribute)):
            continue
        if not _is_device_ref(node.value, aliases):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                aliases.add(target.id)
    return aliases


def _is_device_ref(node, aliases):
    if isinstance(node, ast.Name):
        return node.id in aliases or _matches_device(node.id.lower())
    if isinstance(node, ast.Attribute):
        return _matches_device(_dotted_name(node))
    return False


def _literal_name(node):
    """返回 getattr/setattr 的名字实参（仅当它是字符串字面量）。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _getattr_device_arg(node, aliases):
    """若 ``node`` 是 ``getattr(<设备>, ...)``，返回设备实参，否则 ``None``。"""
    if not isinstance(node, ast.Call):
        return None
    if not (isinstance(node.func, ast.Name) and node.func.id == "getattr" and node.args):
        return None
    return node.args[0] if _is_device_ref(node.args[0], aliases) else None


def _saved_device_methods(nodes, aliases):
    """收集 ``method = getattr(<设备>, <名字>)`` 保存下来的变量名。"""
    saved = {}
    for node in nodes:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        if _getattr_device_arg(node.value, aliases) is None:
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                saved[target.id] = node.value
    return saved


def dynamic_routing_sites(tree, relative_path):
    """返回按名字访问设备的节点，按源码位置排序。

    四类违规：

    - ``getattr(<设备>, <变量>)``：用运行时名字选设备能力（含只查询不调用）；
    - ``getattr(<设备>, <名字>)()``：立即转发；
    - ``method = getattr(<设备>, <名字>)`` 之后 ``method(...)``：保存后转发；
    - ``setattr(<设备>, ...)``：按名字改写设备状态。

    ``DYNAMIC_ROUTING_BOUNDARIES`` 中的能力检查函数允许按名字“探测”（不调用）。
    """
    violations = []
    for scope, nodes in _scope_bodies(tree):
        allowed = (relative_path, scope) in DYNAMIC_ROUTING_BOUNDARIES
        aliases = _device_aliases(nodes)
        saved = _saved_device_methods(nodes, aliases)
        # 立即转发的 getattr 节点由外层调用计入一次，避免同一处算成两条。
        dispatched = {
            id(node.func)
            for node in nodes
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Call)
            and _getattr_device_arg(node.func, aliases) is not None
        }
        for node in nodes:
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Call) and _getattr_device_arg(func, aliases) is not None:
                violations.append(node)
                continue
            if isinstance(func, ast.Name) and func.id in saved:
                violations.append(node)
                continue
            if (
                isinstance(func, ast.Name)
                and func.id == "setattr"
                and node.args
                and _is_device_ref(node.args[0], aliases)
            ):
                violations.append(node)
                continue
            if allowed or id(node) in dispatched:
                continue
            if _getattr_device_arg(node, aliases) is None:
                continue
            if len(node.args) > 1 and _literal_name(node.args[1]) is None:
                violations.append(node)
    return sorted(violations, key=lambda item: (item.lineno, item.col_offset))


class BareExceptTests(unittest.TestCase):
    """裸 ``except`` 无法区分失败类别，生产代码一处都不允许。"""

    def test_production_code_has_no_bare_except(self):
        offenders = [
            f"{_relative(path)}:{node.lineno}"
            for path in _production_sources()
            for node in _bare_catches(_tree(path))
        ]
        self.assertEqual(
            offenders,
            [],
            "生产代码不得使用裸 except，必须写明捕获的异常类型: " + ", ".join(offenders),
        )


class BroadExceptTests(unittest.TestCase):
    """宽泛捕获必须被记录，且存量只减不增。"""

    def test_broad_catch_baseline_matches_production_code(self):
        actual = {}
        for path in _production_sources():
            sites = broad_catch_sites(_tree(path))
            if sites:
                actual[_relative(path)] = tuple(sites)
        self.assertEqual(
            actual,
            BROAD_CATCH_BASELINE,
            "宽泛捕获基线必须与代码严格相等：新增一处宽泛捕获等于把失败类别重新混在一起；"
            "收窄或删除后同步收缩基线（不是扩大基线）",
        )

    def test_broad_except_never_silently_swallows(self):
        offenders = [
            f"{_relative(path)}:{handler.lineno}"
            for path in _production_sources()
            for handler in _broad_catches(_tree(path))
            if _is_silent(handler)
        ]
        self.assertEqual(
            offenders,
            [],
            "宽泛捕获不得静默吞掉失败（pass/...），必须记录、降级或重新抛出: "
            + ", ".join(offenders),
        )




class ProductionPrintTests(unittest.TestCase):
    """正式运行包通过日志/事件报告，不向标准输出打印。"""

    def test_runtime_packages_do_not_print(self):
        offenders = [
            f"{_relative(path)}:{node.lineno}"
            for path in _package_sources(*PRINT_FORBIDDEN_PACKAGES)
            for node in _printed_calls(_tree(path))
        ]
        self.assertEqual(
            offenders,
            [],
            "正式运行包不得使用 print；诊断走 logging 或事件回调: " + ", ".join(offenders),
        )



class LegacyImportTests(unittest.TestCase):
    """旧入口已删除：生产代码不得再导入它们，也不得导入不存在的模块路径。"""

    def test_retired_configuration_models_module_stays_deleted(self):
        """S2.2 已按类拆分模型与序列化，不得保留 models.py 再导出空壳。"""
        self.assertFalse(
            (ROOT / "domain" / "configuration" / "models.py").exists(),
            "domain.configuration.models 已退役；模型与序列化分别落在 "
            "versions/serialization/power/plan/mapping/document 模块",
        )

    def test_retired_measurement_services_module_stays_deleted(self):
        """G1 已删除 services.py 兼容层，不得重新引入再导出空壳。"""
        self.assertFalse(
            (ROOT / "application" / "measurements" / "services.py").exists(),
            "application.measurements.services 已退役；服务实现必须在各自的 "
            "cable_loss_service / driver_mapping_service / amplifier_service 模块",
        )

    def test_retired_module_imports_are_detected_in_every_static_form(self):
        """退役模块换成 from-package/相对/动态写法也必须被登记表拦下。"""
        path = ROOT / "application" / "measurements" / "probe.py"
        cases = {
            "absolute module": "import application.measurements.services\n",
            "from package submodule": (
                "from application.measurements import services\n"
            ),
            "relative submodule": "from . import services\n",
            "dynamic literal": (
                "from importlib import import_module\n"
                "import_module('application.measurements.services')\n"
            ),
        }
        for label, source in cases.items():
            with self.subTest(form=label):
                self.assertEqual(
                    _retired_imports(
                        _absolute_import_names(ast.parse(source), path),
                        RETIRED_MODULE_NAMES,
                    ),
                    ["application.measurements.services"],
                )

    def test_production_code_imports_no_retired_modules(self):
        retired = _retired_module_names()
        offenders = []
        for path in _production_sources():
            for module in _retired_imports(
                _absolute_import_names(_tree(path), path), retired
            ):
                offenders.append(f"{_relative(path)} imports {module}")
        self.assertEqual(
            offenders,
            [],
            "生产代码不得导入已退役的旧模块（旧入口由步骤 1 的登记表唯一登记）: "
            + "; ".join(offenders),
        )

    def test_production_imports_resolve_to_existing_modules(self):
        missing = []
        for path in _production_sources():
            for module in _first_party_imports(_tree(path), path):
                if not _module_exists(module):
                    missing.append(f"{_relative(path)} imports {module}")
        self.assertEqual(
            missing,
            [],
            "生产代码导入了不存在的第一方模块路径（含已退役的包内旧实现）: "
            + "; ".join(missing),
        )



class RetiredConfigurationSymbolTests(unittest.TestCase):
    """S1.2 删除的 1.0 schema 读取符号不得以定义/绑定/属性形式回归。"""

    def test_retired_1_0_symbols_are_not_defined_or_bound_anywhere(self):
        offenders = []
        for path in _retired_symbol_scan_files():
            tree = _tree(path)
            relative = _relative(path)
            for name in sorted(_bound_names(tree) & RETIRED_CONFIGURATION_SYMBOLS):
                offenders.append(f"{relative} binds {name}")
            for name in sorted(
                _attribute_names(tree) & RETIRED_CONFIGURATION_ATTRIBUTES
            ):
                offenders.append(f"{relative} accesses .{name}")
        self.assertEqual(
            offenders,
            [],
            "1.0 schema 读取符号已退役，不得再定义、绑定或按属性访问: "
            + "; ".join(offenders),
        )

    def test_restricted_pathlike_and_legacy_power_supply_symbols(self):
        models_path = ROOT / "domain" / "configuration" / "models.py"
        if models_path.exists():
            tree = _tree(models_path)
            residual = sorted(_bound_names(tree) & RETIRED_CONFIGURATION_MODEL_SYMBOLS)
            self.assertEqual(
                residual,
                [],
                "domain/configuration/models.py 不得再定义/绑定退役符号: "
                + ", ".join(residual),
            )
            self.assertFalse(
                _models_module_imports_os(tree),
                "domain/configuration/models.py 不再需要 os；PathLike 退役后不得重新导入",
            )
        offenders = []
        for path in _retired_symbol_scan_files():
            offenders.extend(
                _configuration_model_import_violations(_tree(path), _relative(path))
            )
        self.assertEqual(
            offenders,
            [],
            "不得从 domain.configuration.models 导入或按属性访问退役符号: "
            + "; ".join(offenders),
        )

    def test_retired_symbol_scope_exclusions_still_exist(self):
        """豁免只对确认过的同名符号生效；豁免对象漂移后检查应立即失败。"""
        for relative, symbol, kind in RETIRED_SYMBOL_SCOPE_EXCLUSIONS:
            with self.subTest(file=relative, symbol=symbol):
                tree = _tree(ROOT / relative)
                if kind == "binding":
                    self.assertIn(symbol, _bound_names(tree))
                elif kind == "parameter":
                    arguments = {
                        node.arg for node in ast.walk(tree) if isinstance(node, ast.arg)
                    }
                    self.assertIn(symbol, arguments)
                elif kind == "definition":
                    definitions = {
                        node.name
                        for node in ast.walk(tree)
                        if isinstance(
                            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                        )
                    }
                    self.assertIn(symbol, definitions)
                else:
                    self.fail(f"未知的豁免类型: {kind}")

    def test_checker_sees_alias_imports_and_attribute_access(self):
        """检查器必须覆盖多行 import、alias（asname）与 Attribute.attr。"""
        source = (
            "import PowerChannelPlan as Plan\n"
            "from somewhere import (\n"
            "    _is_legacy_plan,\n"
            "    _first_mapping as first,\n"
            ")\n"
            "def _validate_channels():\n"
            "    pass\n"
            "value = object()\n"
            "value.legacy_power_supply = None\n"
        )
        tree = ast.parse(source)
        bound = _bound_names(tree)
        for name in (
            "PowerChannelPlan",
            "Plan",
            "_is_legacy_plan",
            "_first_mapping",
            "first",
            "_validate_channels",
        ):
            with self.subTest(name=name):
                self.assertIn(name, bound)
        self.assertIn("legacy_power_supply", _attribute_names(tree))


class DynamicDeviceRoutingTests(unittest.TestCase):
    """设备能力必须由显式端口方法表达，不按名字转发。"""

    def test_production_code_has_no_dynamic_device_routing(self):
        offenders = [
            f"{_relative(path)}:{node.lineno}"
            for path in _package_sources(*RUNTIME_PACKAGES)
            for node in dynamic_routing_sites(_tree(path), _relative(path))
        ]
        self.assertEqual(
            offenders,
            [],
            "不得按名字访问或转发设备能力；请显式声明端口方法: " + ", ".join(offenders),
        )

    def test_routing_boundaries_stay_minimal(self):
        """按名字访问设备的豁免只能是登记过的能力检查函数。"""
        self.assertEqual(
            DYNAMIC_ROUTING_BOUNDARIES,
            frozenset({("application/ports/measurement_instrument.py", "require_measurement_capabilities")}),
        )






class RunFlowEntryGateTests(unittest.TestCase):
    """旧运行流程入口保持删除，最终化与补偿链保持冻结。"""

    def test_production_code_has_no_retired_run_flow_entry(self):
        offenders = [
            f"{_relative(path)}:{lineno}:{name}"
            for path in _production_sources()
            for name, lineno in retired_run_flow_sites(_tree(path))
        ]
        self.assertEqual(
            offenders,
            [],
            "生产代码不得再出现已删除的运行流程入口（连接按钮/独立连接链）: "
            + ", ".join(offenders),
        )

    def test_finalization_and_compensation_chain_is_frozen(self):
        """事务节点不仅要存在，还必须保持正确的直接调用关系。"""
        missing = []
        for relative, contract in FINALIZATION_COMPENSATION_CHAIN.items():
            path = ROOT / relative
            if not path.is_file():
                missing.append(f"{relative} 不存在")
                continue
            missing.extend(missing_contract_items(relative, _tree(path), contract))
        self.assertEqual(
            missing,
            [],
            "最终化/补偿链必须保持存在且守卫唯一：删除、改名或断开调用关系会重新打开"
            "“运行已创建但端口未连接”与“已开始运行被当成未开始撤销”的缺口: "
            + "; ".join(missing),
        )


    def test_only_window_assemblies_open_the_finalization_transaction(self):
        """两种装配互斥，均须经同一个协调器的待提交运行与端口事务。"""
        window_callers = {
            "presentation/qt/quick/configuration_window.py",
        }
        internal_callers = {
            "presentation/qt/application_coordinator.py",
            "presentation/qt/run_finalization.py",
        }
        entry_names = set(SINGLE_FINALIZATION_ENTRY_NAMES)
        callers: dict[str, set[tuple[str, str]]] = {}

        def dotted(node):
            if isinstance(node, ast.Name):
                return node.id
            if isinstance(node, ast.Attribute):
                prefix = dotted(node.value)
                return f"{prefix}.{node.attr}" if prefix else node.attr
            return ""

        for path in _production_sources():
            for node in ast.walk(_tree(path)):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                    continue
                if node.func.attr in entry_names:
                    callers.setdefault(node.func.attr, set()).add(
                        (_relative(path), dotted(node.func.value))
                    )
        problems = []
        for name in SINGLE_FINALIZATION_ENTRY_NAMES:
            actual = callers.get(name, set())
            for window in window_callers:
                if (window, "self.coordinator") not in actual:
                    problems.append(f"{name} 缺少 {window} 的 self.coordinator 委托")
            for caller, receiver in actual:
                allowed = (
                    caller in window_callers and receiver == "self.coordinator"
                    or caller == "presentation/qt/quick/configuration_window.py"
                    and name == "cancel_finalization" and receiver == "coordinator"
                    or caller == "presentation/qt/application_coordinator.py"
                    and receiver == "self._finalization"
                    or caller == "presentation/qt/run_finalization.py" and receiver == "self"
                )
                if not allowed:
                    problems.append(f"{name} 存在越界调用 {caller}: {receiver}")
        self.assertEqual(
            problems,
            [],
            "最终化/提交/失败补偿只能由登记的窗口装配经协调器门面进入事务: "
            + "; ".join(problems),
        )



if __name__ == "__main__":
    unittest.main()
