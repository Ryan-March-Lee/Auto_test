"""PG-04 D10：测量门面的统一会话、查询与阶段收尾契约。"""

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from domain.run.models import RunStatus, default_manifest
from presentation.qt.measurement_session import MeasurementSession
from presentation.qt.measurement_state import MeasurementKind, MeasurementStatus
from presentation.qt.run_flow_state import RunFlowState


class MeasurementSessionTests(unittest.TestCase):
    def setUp(self):
        self.config_path = Path("hardware_config.json")
        self.repository = Mock()
        self.repository.load_manifest.return_value = default_manifest("run-1", status=RunStatus.CREATED)
        self.run = SimpleNamespace(
            run_id="run-1",
            run_directory=Path("D:/runs/current"),
            run_repository=self.repository,
            hardware_connection_path=lambda: Path("D:/runs/current/inputs/hardware_config.json"),
        )
        self.port = Mock()
        self.port.end_stage.return_value = True
        self.controller = Mock()
        self.controller.state.kind = MeasurementKind.AMPLIFIER
        self.controller.state.status = MeasurementStatus.COMPLETED
        self.host = SimpleNamespace(
            prepared_run=self.run,
            instrument_ctrl=self.port,
            _state=RunFlowState.CONNECTED,
            _instrument_ports=Mock(current_port=self.port),
            _log=Mock(),
            _error=Mock(),
            has_unreleased_ports=Mock(return_value=False),
            instrument_recovery_in_progress=Mock(return_value=False),
        )
        self.host._instrument_ports.settle_current_port.return_value = True
        self.host.release_instrument_port = Mock(return_value=True)
        self.host._set_state = Mock(side_effect=lambda state: setattr(self.host, "_state", state))
        self.simulation = Mock()
        self.simulation.context = None
        self.simulation.mock_snapshot_name = None
        self.simulation.is_mock_mode.return_value = False
        self.simulation.current_result_paths.return_value = Mock()
        self.simulation.current_result_query.return_value = Mock()
        self.session = MeasurementSession(
            host=self.host,
            simulation=self.simulation,
            controller=self.controller,
            config_path_provider=lambda: self.config_path,
            stage_result_adoption_factory=None,
        )

    def test_formal_and_simulated_sessions_expose_the_same_run_contract(self):
        self.assertIs(self.session.prepared_run, self.run)
        self.assertIs(self.session.resolve_measurement_session(), self.run)
        self.simulation.context = SimpleNamespace(run_id="sim-1", paths=Mock(), results=Mock())
        self.simulation.is_mock_mode.return_value = True
        self.assertIs(self.session.resolve_measurement_session(), self.run)
        self.assertIn("不连接真实仪器", self.session.measurement_entry_message())

    def test_mock_without_simulation_rejects_stale_connected_formal_state(self):
        self.simulation.is_mock_mode.return_value = True
        self.assertFalse(self.session.measurement_session_ready())
        self.assertIsNone(self.session.resolve_measurement_session())
        self.host._error.assert_called_once()

    def test_simulated_config_path_tracks_current_coordinator_path(self):
        self.simulation.context = SimpleNamespace(run_id="sim-1")
        self.assertEqual(self.session.measurement_config_path(), str(self.config_path))
        self.config_path = Path("D:/runs/new/hardware_config.json")
        self.assertEqual(
            self.session.measurement_config_path(), str(self.config_path)
        )

    def test_stage_status_query_stays_behind_the_facade(self):
        self.repository.load_manifest.return_value = SimpleNamespace(
            stages={"cable_loss": SimpleNamespace(status="completed")}
        )
        self.assertEqual(self.session.load_stage_statuses(), {"cable_loss": "completed"})
        self.repository.load_manifest.assert_called_once_with("run-1")

    def test_stage_report_reads_the_manifest_once_for_statuses_and_blocks(self):
        manifest = default_manifest("run-1", status=RunStatus.CREATED)
        self.repository.load_manifest.return_value = manifest

        report = self.session.stage_report(("cable_loss", "amplifier"))

        self.repository.load_manifest.assert_called_once_with("run-1")
        self.assertEqual(set(report.statuses), set(manifest.stages))
        self.assertEqual(set(report.block_reasons), {"cable_loss", "amplifier"})

    def test_readiness_shares_the_unreleased_port_gate_with_resolution(self):
        self.assertTrue(self.session.measurement_session_ready())
        self.host.has_unreleased_ports.return_value = True

        self.assertFalse(self.session.measurement_session_ready())
        self.assertIsNone(self.session.resolve_measurement_run())

    def test_quick_workspace_refreshes_connected_stage_blocks_through_facade(self):
        from presentation.qt.measurement_session import StageReport
        from presentation.qt.quick.workspace import Workspace

        self.session.load_stage_statuses = Mock(return_value={"cable_loss": "completed"})
        self.session.measurement_stage_start_reason = Mock(return_value=None)
        self.session.stage_report = Mock(
            return_value=StageReport(
                statuses={"cable_loss": "completed"},
                block_reasons={"cable_loss": None, "amplifier": None},
            )
        )
        workspace = SimpleNamespace(
            coordinator=SimpleNamespace(measurement_session=self.session),
            _sessions={"cable_loss": object(), "amplifier": object()},
            _run_state=Mock(),
            _rail=Mock(),
            _start_blocks={},
        )
        workspace._run_state.restore_statuses.return_value = {"cable_loss": "completed"}

        Workspace._refresh_start_blocks(workspace)

        workspace._run_state.restore_statuses.assert_called_once_with(
            {"cable_loss": "completed"}
        )
        self.session.stage_report.assert_called_once_with(
            workspace._sessions
        )
        self.assertEqual(workspace._start_blocks, {"cable_loss": None, "amplifier": None})

    def test_unreleased_ports_and_non_connected_state_block_measurement(self):
        self.host.has_unreleased_ports.return_value = True
        self.assertIsNone(self.session.resolve_measurement_run())
        self.host.has_unreleased_ports.return_value = False
        self.host._state = RunFlowState.RECONNECT_REQUIRED
        self.assertIsNone(self.session.resolve_measurement_run())
        self.assertEqual(self.host._error.call_count, 2)

    def test_current_run_queries_never_emit_errors(self):
        self.assertEqual(self.session.current_run_id(), "run-1")
        self.assertIs(self.session.current_result_paths(), self.simulation.current_result_paths.return_value)
        self.assertIs(self.session.current_result_query(), self.simulation.current_result_query.return_value)
        self.host._error.assert_not_called()

    def test_archival_location_rejects_other_run_and_escaping_path(self):
        self.assertEqual(self.session.archival_location("run-1"), str(Path("D:/runs/current")))
        self.assertEqual(
            self.session.archival_location("run-1", "artifacts/report.html"),
            str(Path("D:/runs/current/artifacts/report.html")),
        )
        self.assertIsNone(self.session.archival_location("other-run"))
        self.assertIsNone(self.session.archival_location("run-1", "results/data.json"))
        self.assertEqual(self.host._log.call_count, 2)

    def test_completed_stage_reuses_port_after_settlement(self):
        self.assertTrue(self.session.release_port_after_measurement())
        self.host._instrument_ports.settle_current_port.assert_called_once_with()
        self.host.release_instrument_port.assert_not_called()
        self.host._set_state.assert_not_called()

    def test_failed_stage_closes_port_and_requires_reconnect(self):
        self.controller.state.status = MeasurementStatus.FAILED
        self.assertTrue(self.session.release_port_after_measurement())
        self.host.release_instrument_port.assert_called_once_with()
        self.host._set_state.assert_called_once_with(RunFlowState.RECONNECT_REQUIRED)

    def test_cleanup_failure_requires_manual_cleanup(self):
        self.controller.state.status = MeasurementStatus.CANCELLED
        self.host.release_instrument_port.return_value = False
        self.assertFalse(self.session.release_port_after_measurement())
        self.host._set_state.assert_called_once_with(RunFlowState.MANUAL_CLEANUP_REQUIRED)


class PageSessionUnfinishedResumeProjectionTests(unittest.TestCase):
    """S3.3：共享页面会话与只读加载辅助的未完成加载投影边界。"""

    def test_attach_and_clear_resume_task_only_changes_label_not_run_state(self):
        from presentation.qt.measurement_page_session import (
            MeasurementPageSession,
            PagePhase,
        )

        session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        self.assertFalse(session.resume_loaded)
        self.assertEqual(session.start_text, "开始测试")

        self.assertTrue(
            session.attach_resume_task("20261224T010000Z_a1b2c3d4:cable_loss")
        )
        self.assertTrue(session.resume_loaded)
        self.assertEqual(session.start_text, "继续测量")
        snap = session.snapshot()
        self.assertEqual(snap.phase, PagePhase.IDLE)
        self.assertEqual(snap.start_commits, 0)
        self.assertEqual(snap.status, MeasurementStatus.IDLE)
        # 绑定未完成存档后仍不自动进入测量态
        self.assertFalse(session.confirm_start(True))

        session.clear_resume_task()
        self.assertFalse(session.resume_loaded)
        self.assertEqual(session.start_text, "开始测试")

        session.attach_resume_task("20261224T010000Z_a1b2c3d4:cable_loss")
        session.close()
        self.assertFalse(session.resume_loaded)
        self.assertFalse(
            session.attach_resume_task("20261224T010000Z_a1b2c3d4:cable_loss")
        )
        with self.assertRaises(ValueError):
            MeasurementPageSession(MeasurementKind.AMPLIFIER).attach_resume_task("  ")

    def test_stage_result_loading_unfinished_helpers_never_adopt_or_touch_results(self):
        from presentation.qt.stage_result_loading import (
            is_unfinished_load_key,
            list_unfinished_resume_tasks,
            load_unfinished_resume_task,
        )

        discovery = Mock()
        summary = SimpleNamespace(stage_task_id="run:cable_loss")
        detail = SimpleNamespace(summary=summary, points=())
        discovery.list_incomplete_tasks.return_value = (summary,)
        discovery.load_task.return_value = detail
        results = Mock()

        self.assertEqual(list_unfinished_resume_tasks(None), ())
        listed = list_unfinished_resume_tasks(discovery)
        self.assertEqual(listed, (summary,))
        discovery.load_task.assert_not_called()

        loaded = load_unfinished_resume_task(discovery, summary.stage_task_id)
        self.assertIs(loaded, detail)
        discovery.load_task.assert_called_once_with(summary.stage_task_id)
        results.method_calls.clear()
        from presentation.qt.load_target_model import UNFINISHED_LOAD_KEY

        self.assertTrue(is_unfinished_load_key(UNFINISHED_LOAD_KEY))
        self.assertFalse(is_unfinished_load_key("cable_loss"))
        self.assertEqual(results.method_calls, [])

        # 传入 view_model 时委托其只读加载，不触碰 discovery.load_task 或校准结果
        vm = Mock()
        vm.load_task.return_value = "projection"
        self.assertEqual(
            load_unfinished_resume_task(
                discovery, summary.stage_task_id, view_model=vm
            ),
            "projection",
        )
        vm.load_task.assert_called_once_with(summary.stage_task_id)
        self.assertEqual(discovery.load_task.call_count, 1)


if __name__ == "__main__":
    unittest.main()
