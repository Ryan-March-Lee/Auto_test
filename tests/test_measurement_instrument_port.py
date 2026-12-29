"""步骤 8：测量服务只接受显式设备协议，能力不足在构造阶段失败。

本文件把两件事固定为回归契约：

1. :class:`application.ports.measurement_instrument.MeasurementInstrumentPort` 覆盖三个正式测量服务实际
   调用的全部设备方法，能力集合按服务显式声明；
2. 服务构造阶段校验能力、运行 ID 和可选注入依赖，不再用 ``getattr`` 在测量
   途中猜测缺失属性，也不接受未声明的动态设备对象。
"""

import ast
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path

from application.dto.measurement_requests import MeasurementRequest
from application.measurements.amplifier_service import AmplifierMeasurementService
from application.measurements.cable_loss_service import CableLossService
from application.measurements.driver_mapping_service import DriverPowerMappingService
from application.ports.measurement_instrument import (
    DRIVER_POWER_CAPABILITIES,
    DUT_POWER_CAPABILITIES,
    SIGNAL_MEASUREMENT_CAPABILITIES,
    InstrumentCapabilityError,
    MainAmplifierPowerPort,
    MeasurementInstrumentPort,
    PowerRecoveryPort,
    SpectrumRecoveryPort,
    require_measurement_capabilities,
)
from instrument.safety import InstrumentSafetyError
from tests.contract_doubles import amplifier_inputs
from tests.fakes import RecordingSafetyCleanup

SERVICE_DIRECTORY = (
    Path(__file__).resolve().parents[1] / "application" / "measurements"
)
SERVICE_BASE_CLASS_NAMES = frozenset({"_Service", "ServiceBase"})


def _service_module_paths(directory=SERVICE_DIRECTORY):
    """测量服务模块族：显式基类/恢复编排、``*_service`` 以及 ``_Service`` 子类。

    门禁必须跟着服务模块族扫描，否则新服务模块里的 ``self.inst_ctrl`` 调用会绕过
    能力集合断言。G1 拆分出独立服务模块后，扫描范围按命名与类继承递归发现，
    不再依赖某个固定文件名，也不会漏掉子包里的服务模块。
    """
    paths = []
    for path in sorted(directory.rglob("*.py")):
        if path.name == "__init__.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        inherits_service_base = any(
            isinstance(node, ast.ClassDef)
            and any(
                ast.unparse(base).split(".")[-1] in SERVICE_BASE_CLASS_NAMES
                for base in node.bases
            )
            for node in ast.walk(tree)
        )
        if (
            path.stem in {"service_base", "amplifier_recovery"}
            or path.stem.endswith("_service")
            or inherits_service_base
        ):
            paths.append(path)
    return tuple(paths)


def _service_trees():
    return [
        ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        for path in _service_module_paths()
    ]


CABLE_LOSS_CONFIG = {"test_frequencies": [1.0], "attenuator": {"type": "0dB"}}
DRIVER_MAPPING_CONFIG = {
    "test_frequencies": [1.0],
    "attenuator": {"type": "0dB"},
    "signal_source": {"start_power": -20, "stop_power": -20, "step": 1},
}
AMPLIFIER_CONFIG = amplifier_inputs(
    attenuator_db=0.0, supplies=(("PS1", "CH1"),)
)


class _FullInstrument:
    """实现三类测量全部能力的设备替身，并记录硬件动作。"""

    signal_gen = object()

    def __init__(self):
        self.operations = []

    def set_power(self, power):
        self.operations.append(("set_power", power))

    def set_frequency(self, frequency):
        self.operations.append(("set_frequency", frequency))

    def set_center_frequency(self, frequency):
        self.operations.append(("set_center_frequency", frequency))

    def set_span(self, span):
        self.operations.append(("set_span", span))

    def rf_output_on(self):
        self.operations.append(("rf_output_on",))

    def rf_output_off(self):
        self.operations.append(("rf_output_off",))

    def measure_power_with_average(self):
        self.operations.append(("measure_power",))
        return -10.0

    def setup_driver_amplifier_power(self):
        self.operations.append(("setup_driver_amplifier_power",))

    def power_on_driver(self):
        self.operations.append(("power_on_driver",))

    def power_off_driver(self):
        self.operations.append(("power_off_driver",))

    def setup_dut_power(self):
        self.operations.append(("setup_dut_power",))

    def power_on_sequence(self):
        self.operations.append(("power_on_sequence",))

    def power_off_sequence(self):
        self.operations.append(("power_off_sequence",))

    def read_voltage(self, _name, _channel):
        return 5.0

    def read_current(self, _name, _channel):
        return 1.0

    def close_all(self, close_rf=False):
        return []


class _MissingCapabilities:
    """隐藏指定能力，用于验证构造阶段的能力校验。"""

    def __init__(self, instrument, *hidden):
        self._instrument = instrument
        self._hidden = set(hidden)

    def __getattr__(self, name):
        if name in self._hidden:
            raise AttributeError(name)
        return getattr(self._instrument, name)


def _build(service_type, instrument, config, **kwargs):
    kwargs.setdefault("run_id", "run-step-8")
    kwargs.setdefault("safety_cleanup", RecordingSafetyCleanup())
    if service_type is DriverPowerMappingService:
        return service_type(config, instrument, {"cable_losses": {}}, **kwargs)
    if service_type is AmplifierMeasurementService:
        return service_type(config, instrument, {"cable_losses": {}}, None, **kwargs)
    return service_type(config, instrument, **kwargs)


SERVICE_CASES = (
    (CableLossService, CABLE_LOSS_CONFIG, SIGNAL_MEASUREMENT_CAPABILITIES),
    (
        DriverPowerMappingService,
        DRIVER_MAPPING_CONFIG,
        SIGNAL_MEASUREMENT_CAPABILITIES + DRIVER_POWER_CAPABILITIES,
    ),
    (
        AmplifierMeasurementService,
        AMPLIFIER_CONFIG,
        SIGNAL_MEASUREMENT_CAPABILITIES + DUT_POWER_CAPABILITIES,
    ),
)


def _inst_ctrl_capability(node):
    """``self.inst_ctrl.<capability>`` → ``<capability>``，否则返回 None。"""
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "inst_ctrl"
        and isinstance(node.value.value, ast.Name)
        and node.value.value.id == "self"
    ):
        return node.attr
    return None


def _declared_service_capabilities():
    """每个正式服务声明的设备能力集合。

    ``AmplifierMeasurementService`` 在驱动模式下才要求驱动电源能力，静态扫描无法
    知道构造参数，因此按“驱动模式允许的超集”检查；模式收窄仍由构造期
    ``required_capabilities`` 校验负责。
    """
    declared = {
        service_type.__name__: capabilities
        for service_type, _config, capabilities in SERVICE_CASES
    }
    declared[AmplifierMeasurementService.__name__] = (
        SIGNAL_MEASUREMENT_CAPABILITIES
        + DUT_POWER_CAPABILITIES
        + DRIVER_POWER_CAPABILITIES
        + tuple(
            name
            for name in dir(MainAmplifierPowerPort)
            if not name.startswith("_")
        )
    )
    return declared


def _service_capability_offenders(paths, trees):
    """返回服务类调用了自身未声明设备能力的位置。

    每个服务类单独判定，不把三个服务的调用合并成一个全局集合；否则线损服务调用
    驱动电源能力会被“别的服务也调用过”掩盖。未登记能力集合的服务类直接失败，
    防止新服务绕过声明。
    """
    declared = _declared_service_capabilities()
    offenders = []
    for path, tree in zip(paths, trees):
        for node in ast.walk(tree):
            if (
                not isinstance(node, ast.ClassDef)
                or not node.name.endswith("Service")
                or node.name in SERVICE_BASE_CLASS_NAMES
            ):
                continue
            if node.name not in declared:
                offenders.append(f"{path.name}:{node.name} 未登记设备能力集合")
                continue
            for child in ast.walk(node):
                capability = _inst_ctrl_capability(child)
                if capability is not None and capability not in declared[node.name]:
                    offenders.append(f"{path.name}:{node.name} 调用了 {capability}")
    return offenders


class MeasurementInstrumentPortTests(unittest.TestCase):
    def test_migrated_contracts_are_not_reexported_from_instrument(self):
        import instrument.ports as legacy_ports

        migrated = (
            "DRIVER_POWER_CAPABILITIES",
            "DUT_POWER_CAPABILITIES",
            "SIGNAL_MEASUREMENT_CAPABILITIES",
            "InstrumentCapabilityError",
            "MeasurementInstrumentPort",
            "PowerRecoveryPort",
            "SpectrumRecoveryPort",
            "require_measurement_capabilities",
        )
        for name in migrated:
            with self.subTest(contract=name):
                self.assertFalse(
                    hasattr(legacy_ports, name),
                    f"instrument.ports 不应再导出 {name}",
                )
        for contract in (
            InstrumentCapabilityError,
            MeasurementInstrumentPort,
            PowerRecoveryPort,
            SpectrumRecoveryPort,
            require_measurement_capabilities,
        ):
            with self.subTest(owner=contract.__name__):
                self.assertEqual(
                    contract.__module__,
                    "application.ports.measurement_instrument",
                )

    def test_device_side_contracts_stay_in_instrument(self):
        from instrument.ports import (
            InstrumentSession,
            InstrumentState,
            PowerSupplyPort,
            SignalGeneratorPort,
            SpectrumAnalyzerPort,
        )

        for contract in (
            InstrumentSession,
            InstrumentState,
            PowerSupplyPort,
            SignalGeneratorPort,
            SpectrumAnalyzerPort,
        ):
            with self.subTest(contract=contract.__name__):
                self.assertEqual(contract.__module__, "instrument.ports")

    def test_recovery_ports_remain_runtime_checkable(self):
        class _PowerRecovery:
            def confirm_rf_off(self):
                pass

            def recover_power_supply(self, supply_id, *, report, check_cancelled, verify_bias):
                pass

            def hold_power_shutdown(self, reason, *, supply_id):
                pass

        class _SpectrumRecovery:
            def recover_spectrum_analyzer(self, *, check_cancelled):
                pass

            def verify_active_bias(self, *, check_cancelled):
                pass

        self.assertIsInstance(_PowerRecovery(), PowerRecoveryPort)
        self.assertIsInstance(_SpectrumRecovery(), SpectrumRecoveryPort)
        self.assertNotIsInstance(object(), PowerRecoveryPort)
        self.assertNotIsInstance(object(), SpectrumRecoveryPort)

    def test_capability_sets_are_a_literal_public_contract(self):
        signal = (
            "set_frequency",
            "set_power",
            "set_center_frequency",
            "set_span",
            "rf_output_on",
            "rf_output_off",
            "measure_power_with_average",
        )
        driver = (
            "setup_driver_amplifier_power",
            "power_on_driver",
            "power_off_driver",
        )
        dut = (
            "setup_dut_power",
            "power_on_sequence",
            "power_off_sequence",
            "read_voltage",
            "read_current",
        )

        self.assertEqual(SIGNAL_MEASUREMENT_CAPABILITIES, signal)
        self.assertEqual(DRIVER_POWER_CAPABILITIES, driver)
        self.assertEqual(DUT_POWER_CAPABILITIES, dut)
        self.assertEqual(CableLossService.required_capabilities(CABLE_LOSS_CONFIG), signal)
        self.assertEqual(
            DriverPowerMappingService.required_capabilities(DRIVER_MAPPING_CONFIG),
            signal + driver,
        )
        self.assertEqual(
            AmplifierMeasurementService.required_capabilities(AMPLIFIER_CONFIG),
            signal + dut,
        )
        self.assertEqual(
            AmplifierMeasurementService.required_capabilities(
                replace(AMPLIFIER_CONFIG, driver_enabled=True)
            ),
            signal + dut + driver,
        )

    def test_capability_validation_returns_the_same_instrument(self):
        instrument = _FullInstrument()

        validated = require_measurement_capabilities(
            instrument,
            requirement="contract-test",
            capabilities=SIGNAL_MEASUREMENT_CAPABILITIES,
        )

        self.assertIs(validated, instrument)
        self.assertEqual(instrument.operations, [])

    def test_protocol_covers_every_capability_the_services_call(self):
        used = {
            capability
            for tree in _service_trees()
            for node in ast.walk(tree)
            if (capability := _inst_ctrl_capability(node)) is not None
        }
        declared = (
            set(SIGNAL_MEASUREMENT_CAPABILITIES)
            | set(DRIVER_POWER_CAPABILITIES)
            | set(DUT_POWER_CAPABILITIES)
            | {
                name
                for name in dir(MainAmplifierPowerPort)
                if not name.startswith("_")
            }
        )
        protocol = {
            name for name in dir(MeasurementInstrumentPort) if not name.startswith("_")
        } | {
            name for name in dir(MainAmplifierPowerPort) if not name.startswith("_")
        }

        self.assertLessEqual(used, declared, "服务调用了未声明的设备能力")
        self.assertEqual(declared - protocol, set(), "MeasurementInstrumentPort 缺少设备方法")

    def test_power_cleanup_uses_only_declared_capabilities(self):
        declared_by_service = {
            "DriverPowerMappingService": (
                SIGNAL_MEASUREMENT_CAPABILITIES + DRIVER_POWER_CAPABILITIES
            ),
            "AmplifierMeasurementService": (
                SIGNAL_MEASUREMENT_CAPABILITIES + DUT_POWER_CAPABILITIES
            ),
        }
        checked = 0
        for tree in _service_trees():
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef) or node.name not in declared_by_service:
                    continue
                for call in ast.walk(node):
                    if not isinstance(call, ast.Call):
                        continue
                    # 主功放在同一个设备关断能力外加重连策略，驱动映射直接传入。
                    targets = [keyword.value for keyword in call.keywords if keyword.arg == "power_cleanup"]
                    if isinstance(call.func, ast.Attribute) and call.func.attr == "_cleanup_amplifier":
                        targets.extend(call.args)
                    for target in targets:
                        capability = _inst_ctrl_capability(target)
                        self.assertIsNotNone(
                            capability,
                            f"{node.name} 的 power_cleanup 必须来自已声明的设备能力",
                        )
                        self.assertIn(capability, declared_by_service[node.name])
                        checked += 1

        self.assertEqual(checked, 2, "应校验两个服务的电源清理能力")

    def test_full_instrument_satisfies_the_runtime_checkable_protocol(self):
        self.assertIsInstance(_FullInstrument(), MeasurementInstrumentPort)
        self.assertNotIsInstance(object(), MeasurementInstrumentPort)

    def test_port_adapter_satisfies_the_measurement_protocol(self):
        from instrument.measurement_adapter import PortMeasurementAdapter
        from instrument.simulation import (
            CommandRecorder,
            SimulatedPowerSupply,
            SimulatedSignalGenerator,
            SimulatedSpectrumAnalyzer,
        )
        from instrument.session import ManagedInstrumentSession

        recorder = CommandRecorder()
        session = ManagedInstrumentSession(
            SimulatedSignalGenerator(recorder),
            SimulatedSpectrumAnalyzer(recorder=recorder),
            SimulatedPowerSupply(recorder),
            ("A", "B"),
        )
        self.assertIsInstance(PortMeasurementAdapter(session), MeasurementInstrumentPort)

    def test_adapter_end_stage_powers_off_driver_channels_outside_the_session_roles(self):
        """会话只按角色认识一组通道；适配器上的驱动电源组不会被漏掉。"""
        from instrument.measurement_adapter import PortMeasurementAdapter
        from instrument.power_control import PowerGroupPlan
        from instrument.session import ManagedInstrumentSession
        from instrument.simulation import (
            CommandRecorder,
            SimulatedPowerSupply,
            SimulatedSignalGenerator,
            SimulatedSpectrumAnalyzer,
        )

        recorder = CommandRecorder()
        supply = SimulatedPowerSupply(recorder)
        signal = SimulatedSignalGenerator(recorder)
        session = ManagedInstrumentSession(
            signal,
            SimulatedSpectrumAnalyzer(recorder=recorder),
            supply,
            ("A", "B"),
        )
        session.validate()
        session.connect()
        session.prepare()
        adapter = PortMeasurementAdapter(
            session,
            dut_power_plan=PowerGroupPlan.from_channels(["A", "B"]),
            driver_power_plan=PowerGroupPlan.from_channels(["C", "D"]),
        )
        adapter.begin_stage()
        adapter.power_on_driver()
        adapter.power_on_sequence()
        adapter.start_measurement()
        adapter.rf_output_on()

        adapter.end_stage()

        self.assertFalse(signal.rf_enabled)
        self.assertEqual(
            supply.outputs, {"A": False, "B": False, "C": False, "D": False}
        )
        self.assertEqual(session.state.value, "prepared")
        # 结算成功后不再需要按组补偿上电记录。
        self.assertEqual(adapter._active_power_groups, {})

    def test_adapter_end_stage_failure_keeps_the_session_unsettled(self):
        """驱动电源组关不掉时不得结算会话；端口必须由调用方关闭。"""
        from instrument.measurement_adapter import PortMeasurementAdapter
        from instrument.power_control import PowerGroupPlan
        from instrument.session import ManagedInstrumentSession
        from instrument.simulation import (
            CommandRecorder,
            SimulatedPowerSupply,
            SimulatedSignalGenerator,
            SimulatedSpectrumAnalyzer,
        )

        recorder = CommandRecorder()
        supply = SimulatedPowerSupply(recorder)
        session = ManagedInstrumentSession(
            SimulatedSignalGenerator(recorder),
            SimulatedSpectrumAnalyzer(recorder=recorder),
            supply,
            ("A", "B"),
        )
        session.validate()
        session.connect()
        session.prepare()
        adapter = PortMeasurementAdapter(
            session,
            dut_power_plan=PowerGroupPlan.from_channels(["A", "B"]),
            driver_power_plan=PowerGroupPlan.from_channels(["C", "D"]),
        )
        adapter.begin_stage()
        adapter.power_on_driver()
        supply.inject_failure("output_off", once=True)

        with self.assertRaises(InstrumentSafetyError) as raised:
            adapter.end_stage()

        self.assertEqual(raised.exception.actions, ("power_supplies",))
        self.assertEqual(session.state.value, "powered")

    def test_measurement_request_annotates_the_instrument_protocol(self):
        self.assertEqual(
            MeasurementRequest.__annotations__["measurement_port"],
            "MeasurementInstrumentPort",
        )


class ServiceCapabilityValidationTests(unittest.TestCase):
    def test_services_require_an_explicit_run_id(self):
        for service_type, config, _capabilities in SERVICE_CASES:
            for run_id in ("", "   ", None):
                with self.subTest(service=service_type.__name__, run_id=run_id):
                    with self.assertRaisesRegex(ValueError, "运行 ID"):
                        _build(service_type, _FullInstrument(), config, run_id=run_id)

    def test_service_rejects_dynamic_device_object(self):
        for service_type, config, capabilities in SERVICE_CASES:
            with self.subTest(service=service_type.__name__):
                with self.assertRaises(InstrumentCapabilityError) as raised:
                    _build(service_type, object(), config)

                self.assertEqual(raised.exception.requirement, service_type.__name__)
                self.assertEqual(raised.exception.missing, capabilities)

    def test_service_rejects_instrument_missing_one_capability(self):
        for service_type, config, capabilities in SERVICE_CASES:
            for capability in capabilities:
                with self.subTest(service=service_type.__name__, missing=capability):
                    instrument = _FullInstrument()
                    with self.assertRaises(InstrumentCapabilityError) as raised:
                        _build(
                            service_type,
                            _MissingCapabilities(instrument, capability),
                            config,
                        )

                    self.assertEqual(raised.exception.missing, (capability,))
                    self.assertEqual(instrument.operations, [], "能力校验不得触达硬件")

    def test_services_reject_none_and_non_callable_capabilities_at_construction(self):
        for service_type, config, capabilities in SERVICE_CASES:
            for invalid in (None, object()):
                with self.subTest(service=service_type.__name__, invalid=type(invalid).__name__):
                    instrument = _FullInstrument()
                    setattr(instrument, capabilities[0], invalid)

                    with self.assertRaises(InstrumentCapabilityError) as raised:
                        _build(service_type, instrument, config)

                    self.assertEqual(raised.exception.missing, (capabilities[0],))
                    self.assertEqual(instrument.operations, [], "能力校验不得触达硬件")

            with self.subTest(service=service_type.__name__, instrument=None):
                with self.assertRaises(InstrumentCapabilityError) as raised:
                    _build(service_type, None, config)
                self.assertEqual(raised.exception.missing, capabilities)

    def test_amplifier_requires_driver_power_only_in_driver_mode(self):
        hidden = _MissingCapabilities(_FullInstrument(), *DRIVER_POWER_CAPABILITIES)

        _build(AmplifierMeasurementService, hidden, AMPLIFIER_CONFIG)

        enabled_config = replace(AMPLIFIER_CONFIG, driver_enabled=True)
        with self.assertRaises(InstrumentCapabilityError) as raised:
            _build(AmplifierMeasurementService, hidden, enabled_config)
        self.assertEqual(raised.exception.missing, DRIVER_POWER_CAPABILITIES)

    def test_amplifier_capability_query_requires_the_formal_inputs(self):
        """能力查询与构造器共用输入契约，不能因类型不符而静默少报驱动能力。"""
        with self.assertRaisesRegex(TypeError, "AmplifierMeasurementInputs"):
            AmplifierMeasurementService.required_capabilities(object())

        enabled = replace(AMPLIFIER_CONFIG, driver_enabled=True)
        self.assertIn(
            DRIVER_POWER_CAPABILITIES[0],
            AmplifierMeasurementService.required_capabilities(enabled),
        )

    def test_service_rejects_invalid_optional_injections_at_construction(self):
        for keyword in ("event_sink", "sleep_fn", "result_repository", "cancellation_token"):
            with self.subTest(keyword=keyword):
                with self.assertRaises(TypeError):
                    _build(
                        CableLossService,
                        _FullInstrument(),
                        CABLE_LOSS_CONFIG,
                        **{keyword: object()},
                    )

    def test_service_rejects_cleanup_port_without_cleanup_method(self):
        for service_type, config, _capabilities in SERVICE_CASES:
            with self.subTest(service=service_type.__name__):
                instrument = _FullInstrument()
                with self.assertRaisesRegex(ValueError, "cleanup"):
                    _build(service_type, instrument, config, safety_cleanup=object())
                self.assertEqual(instrument.operations, [], "清理端口校验不得触达硬件")

    def test_service_rejects_non_mapping_config(self):
        for service_type, _config, _capabilities in SERVICE_CASES:
            with self.subTest(service=service_type.__name__):
                instrument = _FullInstrument()
                with self.assertRaises(TypeError):
                    _build(service_type, instrument, object())
                self.assertEqual(instrument.operations, [], "配置校验不得触达硬件")

    def test_service_rejects_invalid_settle_delay(self):
        for value in (-1, float("nan"), float("inf"), "5", True):
            with self.subTest(settle_delay_s=value):
                with self.assertRaises((TypeError, ValueError)):
                    _build(
                        CableLossService,
                        _FullInstrument(),
                        CABLE_LOSS_CONFIG,
                        settle_delay_s=value,
                    )


class ExplicitDependencyInjectionTests(unittest.TestCase):
    def test_service_keeps_injected_sleep_and_result_saver(self):
        deltas = []
        saved = []
        service = _build(
            CableLossService,
            _FullInstrument(),
            CABLE_LOSS_CONFIG,
            sleep_fn=deltas.append,
            result_repository=saved.append,
        )

        service.sleep_fn(1.5)
        service._save({"ok": True})

        self.assertEqual(deltas, [1.5])
        self.assertEqual(saved, [{"ok": True}])

    def test_result_repository_boundary_is_explicit(self):
        class _Repository:
            def __init__(self):
                self.calls = []

            def save(self, result):
                self.calls.append(result)
                return {"saved": result}

        payload = {"cable_losses": {}}
        caller_owned = _build(CableLossService, _FullInstrument(), CABLE_LOSS_CONFIG)
        self.assertIs(caller_owned._save(payload), payload, "未注入仓储时服务不得自行持久化")

        repository = _Repository()
        service_owned = _build(
            CableLossService,
            _FullInstrument(),
            CABLE_LOSS_CONFIG,
            result_repository=repository,
        )
        self.assertEqual(service_owned._save(payload), {"saved": payload})
        self.assertEqual(repository.calls, [payload])

    def test_service_uses_module_sleep_when_none_is_injected(self):
        service = _build(CableLossService, _FullInstrument(), CABLE_LOSS_CONFIG)

        self.assertIs(service.sleep_fn, time.sleep)

    def test_service_source_has_no_getattr_self_fallback(self):
        offenders = [
            (path.name, node.lineno)
            for path, tree in zip(_service_module_paths(), _service_trees())
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and node.args
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "self"
        ]

        self.assertEqual(offenders, [], f"服务仍存在 getattr(self, ...) 后备: {offenders}")

    def test_recovery_orchestrator_receives_rf_shutdown_instead_of_the_device_port(self):
        """恢复编排只通过注入回调关闭 RF，不能自己持有仪器端口并绕过能力门禁。"""
        from application.measurements.amplifier_recovery import AmplifierRecoveryCoordinator

        class _Instrument:
            def rf_output_off(self):
                raise AssertionError("构造期不应触碰仪器")

        coordinator = AmplifierRecoveryCoordinator(
            _Instrument(),
            run_id="run-recovery-gate",
            event_sink=None,
            check_cancelled=lambda: None,
            wait_or_cancel=lambda _seconds: None,
            rf_output_off=lambda: None,
        )
        self.assertFalse(hasattr(coordinator, "instrument"))

    def test_instrument_capability_calls_only_live_in_the_scanned_family(self):
        """任何模块直接调用 ``self.inst_ctrl`` 都必须落进门禁扫描范围。"""
        scanned = {path.resolve() for path in _service_module_paths()}
        offenders = []
        for path in SERVICE_DIRECTORY.glob("*.py"):
            if path.resolve() in scanned:
                continue
            tree = ast.parse(
                path.read_text(encoding="utf-8-sig"), filename=str(path)
            )
            offenders.extend(
                (path.name, node.lineno)
                for node in ast.walk(tree)
                if _inst_ctrl_capability(node) is not None
            )
        self.assertEqual(
            offenders, [], f"存在绕过服务能力门禁的模块: {offenders}"
        )

    def test_service_module_family_covers_every_service_implementation(self):
        """新增服务类不能落到门禁扫描范围之外。"""
        discovered = {
            path.name
            for path in SERVICE_DIRECTORY.rglob("*.py")
            if path.name != "__init__.py"
            for node in ast.walk(
                ast.parse(
                    path.read_text(encoding="utf-8-sig"), filename=str(path)
                )
            )
            if isinstance(node, ast.ClassDef) and node.name.endswith("Service")
        }
        scanned = {path.name for path in _service_module_paths()}
        self.assertEqual(discovered - scanned, set(), "存在未被扫描的服务模块")

    def test_service_scan_recurses_into_subpackages(self):
        """服务模块若放进子包，仍必须被能力门禁扫描到。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "session").mkdir()
            (root / "session" / "hidden_service.py").write_text(
                "class HiddenService(_Service):\n    pass\n", encoding="utf-8"
            )
            scanned = {
                path.relative_to(root).as_posix()
                for path in _service_module_paths(root)
            }
        self.assertIn("session/hidden_service.py", scanned)

    def test_each_service_only_uses_its_declared_device_capabilities(self):
        """能力检查按服务分别判定，不能用其他服务的能力扩充自己的集合。"""
        offenders = _service_capability_offenders(
            _service_module_paths(), _service_trees()
        )
        self.assertEqual(
            offenders, [], "服务调用了未声明的设备能力: " + "; ".join(offenders)
        )

    def test_capability_scope_is_per_service_not_a_global_union(self):
        """线损服务调用驱动电源能力必须被拦下，即使别的服务声明了它。"""
        source = (
            "class CableLossService:\n"
            "    def run(self):\n"
            "        self.inst_ctrl.power_on_driver()\n"
        )
        offenders = _service_capability_offenders(
            (Path("cable_loss_service.py"),), (ast.parse(source),)
        )
        self.assertEqual(
            offenders,
            ["cable_loss_service.py:CableLossService 调用了 power_on_driver"],
        )

    def test_split_service_modules_remain_in_the_capability_scan_family(self):
        """G1 拆分出的独立服务模块必须继续被能力检查扫描，不能因改名绕过。"""
        scanned = {path.name for path in _service_module_paths()}
        self.assertTrue(
            {
                "service_base.py",
                "cable_loss_service.py",
                "driver_mapping_service.py",
                "amplifier_service.py",
                "amplifier_recovery.py",
            }
            <= scanned,
            "服务能力扫描范围缺少: " + ", ".join(
                sorted(
                    {
                        "service_base.py",
                        "cable_loss_service.py",
                        "driver_mapping_service.py",
                        "amplifier_service.py",
                        "amplifier_recovery.py",
                    }
                    - scanned
                )
            ),
        )


if __name__ == "__main__":
    unittest.main()
