"""真实主功放断点入口与授权续测的离线 VISA 集成证据。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from application.measurements.amplifier_service import AmplifierMeasurementService
from application.ports.cancellation import CancellationToken
from application.dto.resume import CreateResumeTaskRequest, FrozenDocument, FrozenDocumentKind
from application.dto.measurement_results import (
    DriverMappingInput,
    DriverMappingRawPoint,
    DriverMappingTargetPoint,
)
from domain.resume.models import PlannedMeasurementGrid, StageTaskIdentity
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
from app.gui_runtime import _ResumeStartupPortFacade
from tests.contract_doubles import amplifier_inputs
from tests.fakes import safety_cleanup_for
from tests.test_main_amplifier_power_production import (
    _build,
    _config,
    _snapshot,
    _trace,
)


class MainAmplifierPowerEntryIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run_id = "20261229T120000Z_ampentry"
        self.stage_task_id = f"{self.run_id}:amplifier"
        self.store = SqliteResumeStore(
            self.root / "resume.sqlite3", create_schema=True, journal_mode="WAL"
        )

    def test_emergency_during_scan_start_blocks_late_rf_callback(self):
        token = CancellationToken()

        class _RfPort:
            def __init__(self):
                self.rf_enabled = False
                self.calls = []

            def rf_output_on(self):
                self.calls.append("rf_output_on")
                self.rf_enabled = True

        port = _RfPort()

        def emergency_after_measurement_begins():
            token.request_stop(reason="emergency stop")

        facade = _ResumeStartupPortFacade(
            port,
            emergency_after_measurement_begins,
            check_before_rf=token.raise_if_cancelled,
        )
        with self.assertRaises(Exception):
            facade.rf_output_on()
        self.assertEqual(port.calls, [])
        self.assertFalse(port.rf_enabled)

    def _create_pending_task(
        self,
        config,
        *,
        frequencies=(1.0,),
        powers=(-20.0,),
    ) -> PlannedMeasurementGrid:
        self.hardware_config = config
        dut_tokens = tuple(
            f"{item['supply_id']}/{item['channel']}"
            for item in config["power_supply_assignment"]["dut_amplifier"]["power_plan"]["power_sequence"]
        )
        self.dut_routes = tuple(tuple(token.split("/", 1)) for token in dut_tokens)
        driver_tokens = tuple(
            f"{item['supply_id']}/{item['channel']}"
            for item in config["power_supply_assignment"]["driver_amplifier"]["power_plan"]["power_sequence"]
        )
        self.driver_routes = tuple(tuple(token.split("/", 1)) for token in driver_tokens)
        driver_enabled = bool(self.driver_routes)
        grid = PlannedMeasurementGrid(
            stage_task_id=self.stage_task_id,
            stage="amplifier",
            frequencies=tuple(frequencies),
            power_points_dbm=tuple(powers),
        )
        document = FrozenDocument(
            stage_task_id=self.stage_task_id,
            kind=FrozenDocumentKind.CONFIG,
            schema_version="stage-config/1.0",
            body=json.dumps({
                "run_config": {
                    "driver_mode": {
                        "enabled": driver_enabled,
                        "estimated_gain_db": 20.0,
                        "max_input_power": 20.0,
                    }
                },
                "hardware_config": config,
            }).encode(),
        )
        self.store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(self.run_id, "amplifier"),
                grid=grid,
                created_at="2026-12-29T12:00:00Z",
                frozen_documents=(document,),
            )
        )
        return grid

    def _service(
        self,
        port,
        events,
        grid,
        *,
        supplies=None,
        drain=None,
        resumable=True,
        external_driver=False,
    ):
        if supplies is None:
            supplies = self.dut_routes
        if drain is None:
            drain = supplies[-1]
        driver_enabled = bool(self.driver_routes) or external_driver
        driver_input = None
        if driver_enabled:
            driver_input = DriverMappingInput(
                raw_points=(
                    DriverMappingRawPoint(
                        frequency_ghz="1.0",
                        source_power_dbm=-20.0,
                        driver_output_power_dbm=-10.0,
                    ),
                ),
                target_points=(
                    DriverMappingTargetPoint(
                        frequency_ghz="1.0",
                        target_input_power_dbm=-20.0,
                        source_power_dbm=-20.0,
                        driver_output_power_dbm=-10.0,
                    ),
                ),
            )
        inputs = amplifier_inputs(
            frequency_ghz=1.0,
            start_power_dbm=-20.0,
            stop_power_dbm=-20.0,
            compression_db=1.0,
            attenuator_db=30.0,
            driver_enabled=driver_enabled,
            driver_max_input_power_dbm=20.0,
            supplies=supplies,
            drain=drain,
        )
        return AmplifierMeasurementService(
            inputs,
            port,
            {"cable_losses": {"1.0": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0}}},
            driver_input=driver_input,
            run_id=self.run_id,
            stage_task_id=self.stage_task_id if resumable else None,
            resume_store=self.store if resumable else None,
            grid=grid if resumable else None,
            safety_cleanup=safety_cleanup_for(port),
            cancellation_token=CancellationToken(),
            sleep_fn=lambda seconds: events.append(("wait", seconds)),
            settle_delay_s=0.0,
        )

    def test_first_breakpoint_enabled_start_runs_resumable_service_and_powers_production_port(self):
        config = _config(dut=("S1/CH1",), driver=("S1/CH2",), drain="S1/CH1")
        grid = self._create_pending_task(config)
        port, manager, events = _build(
            config=config
        )
        before = _snapshot(manager)

        result = self._service(port, events, grid)._run_resumable()
        _trace("first_breakpoint_resumable", before, manager, events)

        on = [event[1] for event in events if event[0] == "output_command" and event[2] == "ON"]
        self.assertTrue(result["complete"])
        self.assertEqual(on, ["S1/CH1", "S1/CH2"])
        self.assertEqual(on.count("S1/CH1"), 1)
        self.assertEqual(on.count("S1/CH2"), 1)
        waits = [event[1] for event in events if event[0] == "wait"]
        self.assertEqual(waits.count(2.0), 1)
        self.assertEqual(waits, [2.0, 0.0])
        rf_on = next(index for index, event in enumerate(events) if event[:2] == ("rf_command", "ON"))
        last_on = max(
            index for index, event in enumerate(events)
            if event[0] == "output_command" and event[2] == "ON"
        )
        verification_commands = {
            event[2]
            for event in events[last_on + 1:rf_on]
            if event[0] == "readback"
        }
        self.assertTrue(
            any(command.startswith("OUTP? CH1") for command in verification_commands),
            verification_commands,
        )
        self.assertTrue(
            any(command.startswith(":MEASure:VOLTage? CH1") for command in verification_commands),
            verification_commands,
        )
        self.assertTrue(
            any(command.startswith("OUTP? CH2") for command in verification_commands),
            verification_commands,
        )
        self.assertTrue(
            any(command.startswith(":MEASure:VOLTage? CH2") for command in verification_commands),
            verification_commands,
        )
        self.assertLess(on.index("S1/CH1"), on.index("S1/CH2"))
        detail = self.store.load_task(self.stage_task_id)
        self.assertTrue(detail.points, "首次断点启动必须通过生产服务写入测量点")
        off = [event[1] for event in events if event[0] == "output_command" and event[2] == "OFF"]
        self.assertEqual(off, ["S1/CH2", "S1/CH1"])
        first_rf_off = next(index for index, event in enumerate(events) if event == ("rf_command", "OFF"))
        first_power_off = next(
            index for index, event in enumerate(events)
            if event[0] == "output_command" and event[2] == "OFF"
        )
        self.assertLess(first_rf_off, first_power_off)
        quiet_port, quiet_manager, quiet_events = _build(
            config=config
        )
        quiet_before = _snapshot(quiet_manager)
        self._service(quiet_port, quiet_events, grid)._run_resumable()
        after_finalize = quiet_events
        self.assertFalse(
            any(event[0] == "output_command" and event[2] == "ON" for event in after_finalize),
            after_finalize,
        )
        self.assertFalse(
            any(event == ("rf_command", "ON") for event in after_finalize),
            after_finalize,
        )
        _trace("complete_existing_no_new_excitation", quiet_before, quiet_manager, quiet_events)

    def test_first_breakpoint_resumable_start_across_multiple_supplies(self):
        config = _config(
            dut=("S1/CH1", "S2/CH2"),
            driver=("S2/CH1", "S1/CH2"),
            drain="S1/CH1",
        )
        grid = self._create_pending_task(config)
        port, manager, events = _build(config=config)
        before = _snapshot(manager)

        result = self._service(
            port,
            events,
            grid,
        )._run_resumable()

        _trace("first_breakpoint_resumable_multi_supply", before, manager, events)
        self.assertTrue(result["complete"])
        on = [event[1] for event in events if event[0] == "output_command" and event[2] == "ON"]
        self.assertEqual(on, ["S1/CH1", "S2/CH2", "S2/CH1", "S1/CH2"])
        self.assertEqual(on.count("S1/CH1"), 1)
        self.assertEqual(on.count("S2/CH2"), 1)
        self.assertEqual(on.count("S2/CH1"), 1)
        self.assertEqual(on.count("S1/CH2"), 1)
        self.assertLess(on.index("S1/CH1"), on.index("S2/CH2"))
        self.assertLess(on.index("S2/CH2"), on.index("S2/CH1"))
        self.assertLess(on.index("S2/CH1"), on.index("S1/CH2"))
        first_rf_on = next(index for index, event in enumerate(events) if event == ("rf_command", "ON"))
        last_on = max(
            index for index, event in enumerate(events)
            if event[0] == "output_command" and event[2] == "ON"
        )
        for token in on:
            channel = token.split("/", 1)[1]
            self.assertTrue(
                any(
                    event[0] == "readback"
                    and event[2].startswith(f"OUTP? {channel}")
                    for event in events[last_on + 1:first_rf_on]
                ),
                f"{token} must be verified before RF ON",
            )
        off = [event[1] for event in events if event[0] == "output_command" and event[2] == "OFF"]
        # 漏极优先安全规则保留 S1/CH1 在其它 DUT 路由之后的明确位置。
        self.assertEqual(off, ["S1/CH2", "S2/CH1", "S1/CH1", "S2/CH2"])
        rf_off = next(index for index, event in enumerate(events) if event == ("rf_command", "OFF"))
        power_off = next(
            index for index, event in enumerate(events)
            if event[0] == "output_command" and event[2] == "OFF"
        )
        self.assertLess(rf_off, power_off)
        self.assertEqual(
            [event[1] for event in events if event[0] == "wait"],
            [0.25, 0.4, 2.0, 0.0],
        )

    def test_ordinary_service_nonempty_driver_uses_full_power_plan(self):
        config = _config(
            dut=("S1/CH1",),
            driver=("S1/CH2",),
            drain="S1/CH1",
        )
        grid = self._create_pending_task(config)
        port, manager, events = _build(config=config)
        before = _snapshot(manager)
        service = self._service(port, events, grid, resumable=False)

        result = service._run_legacy()

        _trace("ordinary_service_nonempty_driver", before, manager, events)
        self.assertTrue(result["complete"])
        on = [event[1] for event in events if event[0] == "output_command" and event[2] == "ON"]
        self.assertEqual(on, ["S1/CH1", "S1/CH2"])
        self.assertEqual(on.count("S1/CH1"), 1)
        self.assertEqual(on.count("S1/CH2"), 1)
        self.assertEqual(
            [event[1] for event in events if event[0] == "wait"].count(2.0),
            1,
        )

    def test_external_driver_keeps_mapping_and_input_limit_but_powers_only_dut(self):
        config = _config(dut=("S1/CH1",), driver=(), drain="S1/CH1")
        grid = self._create_pending_task(config)
        port, manager, events = _build(config=config)
        before = _snapshot(manager)

        result = self._service(
            port,
            events,
            grid,
            resumable=False,
            external_driver=True,
        )._run_legacy()

        _trace("external_driver_dut_only", before, manager, events)
        self.assertTrue(result["complete"])
        on = [event[1] for event in events if event[0] == "output_command" and event[2] == "ON"]
        self.assertEqual(on, ["S1/CH1"])
        self.assertTrue(any(event[0] == "rf_command" and event[1] == "ON" for event in events))
        source_levels = [
            float(event[2].split()[-1])
            for event in events
            if event[0] == "write" and event[1] == "SG" and event[2].startswith("POW:LEV ")
        ]
        self.assertTrue(source_levels)
        self.assertTrue(all(level <= 20.0 for level in source_levels), source_levels)
        self.assertFalse(any(token.startswith("S1/CH2") for token in on))

    def test_new_or_reused_mapping_enters_full_amplifier_power_flow(self):
        config = _config(
            dut=("S1/CH1",),
            driver=("S1/CH2",),
            drain="S1/CH1",
        )
        grid = self._create_pending_task(config)
        for mapping_branch in ("new_mapping_completed", "existing_mapping_reused"):
            with self.subTest(mapping_branch=mapping_branch):
                port, manager, events = _build(config=config)
                before = _snapshot(manager)
                events.append(("stage", "mapping_begin" if mapping_branch == "new_mapping_completed" else "mapping_skipped_existing"))
                if mapping_branch == "new_mapping_completed":
                    port.setup_driver_amplifier_power()
                    port.power_on_driver()
                    events.append(("stage", "mapping_complete"))
                    port.power_off_driver()
                    events.append(("stage", "driver_off_before_amplifier"))
                    events.append(("stage", "amplifier_begin"))
                else:
                    events.append(("stage", "amplifier_begin_reuse_mapping"))

                service = self._service(port, events, grid, resumable=False)
                result = service._run_legacy()
                _trace(mapping_branch, before, manager, events)

                self.assertTrue(result["complete"])
                amp_stage = next(
                    index for index, event in enumerate(events)
                    if event[0] == "stage" and event[1].startswith("amplifier_begin")
                )
                amp_events = events[amp_stage + 1:]
                mapping_events = events[:amp_stage]
                mapping_on = [
                    event[1] for event in mapping_events
                    if event[0] == "output_command" and event[2] == "ON"
                ]
                self.assertEqual(
                    mapping_on,
                    ["S1/CH2"] if mapping_branch == "new_mapping_completed" else [],
                )
                if mapping_branch == "new_mapping_completed":
                    mapping_off = [
                        event[1] for event in mapping_events
                        if event[0] == "output_command" and event[2] == "OFF"
                    ]
                    self.assertEqual(mapping_off, ["S1/CH2"])
                on = [
                    event[1]
                    for event in amp_events
                    if event[0] == "output_command" and event[2] == "ON"
                ]
                self.assertEqual(on, ["S1/CH1", "S1/CH2"])
                amplifier_on = on[-2:]
                self.assertEqual(amplifier_on, ["S1/CH1", "S1/CH2"])
                self.assertEqual(amplifier_on.count("S1/CH1"), 1)
                self.assertEqual(amplifier_on.count("S1/CH2"), 1)
                self.assertEqual(
                    [event[1] for event in events if event[0] == "wait"].count(2.0),
                    1,
                )
                first_rf_on = next(
                    index for index, event in enumerate(amp_events)
                    if event == ("rf_command", "ON")
                )
                last_amp_on = max(
                    index for index, event in enumerate(amp_events)
                    if event[0] == "output_command" and event[2] == "ON"
                )
                for channel in ("CH1", "CH2"):
                    self.assertTrue(any(
                        event[0] == "readback" and event[2].startswith(f"OUTP? {channel}")
                        for event in amp_events[last_amp_on + 1:first_rf_on]
                    ), f"{channel} must be verified before RF ON")
                off = [
                    event[1]
                    for event in amp_events
                    if event[0] == "output_command" and event[2] == "OFF"
                ]
                self.assertEqual(off[-2:], ["S1/CH2", "S1/CH1"])

        empty_config = _config(
            dut=("S1/CH1",),
            driver=(),
            drain="S1/CH1",
        )
        empty_port, empty_manager, empty_events = _build(config=empty_config)
        empty_before = _snapshot(empty_manager)
        empty_port.setup_driver_amplifier_power()
        empty_port.power_on_driver()
        self.assertFalse(
            any(event[0] == "output_command" for event in empty_events),
            empty_events,
        )
        self.assertFalse(
            any(event[0] == "write" and event[1] == "PS1" and event[2].startswith(":SOURce") for event in empty_events),
            empty_events,
        )
        _trace("driver_mapping_empty_plan_no_dc", empty_before, empty_manager, empty_events)


if __name__ == "__main__":
    unittest.main()
