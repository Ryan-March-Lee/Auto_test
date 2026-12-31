"""PG-04 C3/D10：测量门面只通过注入端口采用外部阶段结果。"""

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from application.ports.stage_result_adoption import ExternalStageResultAdoptionPort
from domain.run.models import RunStatus, default_manifest
from presentation.qt.application_coordinator import ApplicationCoordinator
from presentation.qt.measurement_session import MeasurementSession
from presentation.qt.run_session_state import RunSessionState
from presentation.qt.simulation_session import SimulationSession


from tests.ui.test_resume_ui import (
    RUN_A,
    RUN_B,
    FakeDiscoveryPort,
    FakeInstrumentPort,
    FakeManagementPort,
    FakeSafetyGate,
    FakeStorageBackend,
    make_amplifier_task,
    make_cable_task,
    make_driver_task,
)
from tests.ui.test_resume_ui import ResumeSessionAndPageIntegrationTests as _ResumeFixture


def _coordinator(*, status=RunStatus.CREATED, prepared=True):
    coordinator = ApplicationCoordinator.__new__(ApplicationCoordinator)
    coordinator._run_session = RunSessionState()
    repository = Mock()
    repository.load_manifest.return_value = default_manifest("run-1", status=status)
    coordinator.prepared_run = (
        SimpleNamespace(run_id="run-1", run_repository=repository) if prepared else None
    )
    coordinator.paths = Mock()
    coordinator._simulation = SimulationSession(
        host=coordinator,
        session=coordinator._run_session,
        ports=Mock(current_port=None),
        configuration=Mock(),
        preparation=Mock(),
        discard=Mock(),
        port_factory=Mock(),
        mock_paths=None,
    )
    factory = Mock(return_value=Mock(spec=ExternalStageResultAdoptionPort))
    factory.return_value.adopt.return_value = True
    coordinator._measurement_session = MeasurementSession(
        host=coordinator,
        simulation=coordinator._simulation,
        controller=None,
        config_path_provider=lambda: Path("hardware_config.json"),
        stage_result_adoption_factory=factory,
    )
    return coordinator


class ExternalStageResultAdoptionCoordinatorTests(unittest.TestCase):
    def test_forwards_explicit_selection_to_injected_port(self):
        coordinator = _coordinator()
        self.assertTrue(
            coordinator.adopt_external_stage_result(
                "cable_loss",
                "test_results/cable_loss/20260101T000000Z_abcd.json",
                digest="digest",
                consumer="amplifier",
            )
        )
        coordinator._measurement_session._stage_result_adoption_factory.assert_called_once_with(coordinator.paths)
        coordinator._measurement_session._stage_result_adoption_factory.return_value.adopt.assert_called_once_with(
            coordinator.prepared_run,
            "cable_loss",
            "test_results/cable_loss/20260101T000000Z_abcd.json",
            digest="digest",
            consumer="amplifier",
        )

    def test_factory_uses_current_simulated_result_scope(self):
        coordinator = _coordinator()
        simulated_paths = Mock()
        coordinator._simulated_run = SimpleNamespace(paths=simulated_paths)
        coordinator.adopt_external_stage_result(
            "cable_loss", "selected.json", digest=None, consumer="cable_loss"
        )
        coordinator._measurement_session._stage_result_adoption_factory.assert_called_once_with(simulated_paths)

    def test_no_bound_run_only_previews(self):
        coordinator = _coordinator(prepared=False)
        self.assertIsNone(
            coordinator.adopt_external_stage_result(
                "cable_loss", Path("selected.json"), digest=None, consumer="amplifier"
            )
        )
        coordinator._measurement_session._stage_result_adoption_factory.assert_not_called()
        coordinator._measurement_session._stage_result_adoption_factory.return_value.adopt.assert_not_called()

    def test_terminal_run_only_previews(self):
        coordinator = _coordinator(status=RunStatus.COMPLETED)
        self.assertIsNone(
            coordinator.adopt_external_stage_result(
                "cable_loss", "selected.json", digest=None, consumer="amplifier"
            )
        )
        coordinator._measurement_session._stage_result_adoption_factory.assert_not_called()
        coordinator._measurement_session._stage_result_adoption_factory.return_value.adopt.assert_not_called()

    def test_missing_injection_never_falls_back_to_app(self):
        coordinator = _coordinator()
        coordinator._measurement_session._stage_result_adoption_factory = None
        with self.assertRaisesRegex(RuntimeError, "未注入外部阶段结果采用端口"):
            coordinator.adopt_external_stage_result(
                "cable_loss", "selected.json", digest=None, consumer="amplifier"
            )


class UnfinishedLoadNeverAdoptsExternalResultTests(unittest.TestCase):
    """S3.3：未完成存档只读浏览/加载绝不走正式结果采用与校准登记通道。"""

    def test_browse_and_load_never_call_adopt_external_stage_result(self):
        from presentation.qt.load_target_model import LoadTarget, UNFINISHED_LOAD_KEY
        from presentation.qt.stage_result_loading import (
            list_unfinished_resume_tasks,
            load_unfinished_resume_task,
        )

        summary = SimpleNamespace(
            stage_task_id="20261224T010000Z_a1b2c3d4:amplifier",
            run_id="20261224T010000Z_a1b2c3d4",
        )
        detail = SimpleNamespace(summary=summary, points=("p1", "p2"))
        discovery = Mock()
        discovery.list_incomplete_tasks.return_value = (summary,)
        discovery.load_task.return_value = detail

        coordinator = _coordinator()
        adopt_spy = Mock(wraps=coordinator.adopt_external_stage_result)
        window = SimpleNamespace(
            coordinator=SimpleNamespace(
                measurement_session=SimpleNamespace(
                    adopt_external_stage_result=adopt_spy,
                    adopt=adopt_spy,
                ),
                results=Mock(),
                resume_discovery=discovery,
            ),
            adopt_external_stage_result=adopt_spy,
            cable_loss_page=Mock(),
            driver_mapping_page=Mock(),
            amplifier_page=Mock(),
        )

        # 浏览列表（含纯数据目标构造）只调 list_incomplete_tasks
        listed = list_unfinished_resume_tasks(window.coordinator.resume_discovery)
        self.assertEqual(listed, (summary,))
        target = LoadTarget(UNFINISHED_LOAD_KEY, "未完成测量")
        self.assertEqual(target.key, UNFINISHED_LOAD_KEY)
        discovery.load_task.assert_not_called()

        # 显式加载明细只调 load_task(stage_task_id)，绝不采用为外部正式结果
        loaded = load_unfinished_resume_task(
            window.coordinator.resume_discovery, summary.stage_task_id
        )
        self.assertIs(loaded, detail)
        discovery.load_task.assert_called_once_with(summary.stage_task_id)
        adopt_spy.assert_not_called()
        coordinator._measurement_session._stage_result_adoption_factory.assert_not_called()
        window.cable_loss_page.show_loaded_result.assert_not_called()
        window.amplifier_page.show_loaded_cable_loss.assert_not_called()


class A2BlockerRegressionTests(unittest.TestCase):
    """A2 阻断 1/2/3：上下文、选项 key 与线损结果摘要失败关闭。"""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])
        cls.fixture = _ResumeFixture()
        cls.fixture.app = cls.app

    def _open_selector_for_stage(self, ws, stage):
        self.assertTrue(ws.openLoadSelector(stage))
        self.assertEqual(ws._selector_context[1], stage)

    def _make_workspace(self, backend, *, driver_enabled=True):
        ws, controller, wizard, inst, mgmt, gate, disc = self.fixture._make_workspace(
            backend,
        )
        return ws, controller, wizard, inst, mgmt, gate, disc

    def test_load_unfinished_task_public_slot_requires_current_selector_context(self):
        backend = FakeStorageBackend()
        cable = make_cable_task(backend, RUN_A, name="当前线损", path2_done=2)
        other = make_cable_task(backend, RUN_B, name="其他线损", path2_done=2)
        ws, controller, _wizard, inst, _mgmt, gate, disc = self._make_workspace(backend)
        resume = ws.resume_session_obj
        page = ws.cable_loss_page

        # 上下文缺失时公共槽不加载
        ws.loadUnfinishedTask(cable.sid)
        self.assertFalse(resume.hasLoadedTask)

        self._open_selector_for_stage(ws, "cable_loss")
        ws.picker.selectUnfinished(cable.sid)
        self.assertTrue(resume.hasLoadedTask)
        loaded_sid = resume.loadedStageTaskId
        loaded_projection = resume.detail
        loaded_page = page.result
        self.assertEqual(loaded_sid, cable.sid)

        stale_context = ws._selector_context
        ws._load_generation += 1
        ws.loadUnfinishedTask(cable.sid)
        self.assertEqual(resume.loadedStageTaskId, loaded_sid)
        self.assertEqual(resume.detail, loaded_projection)

        ws._selector_context = stale_context
        controller.is_busy = True
        ws.loadUnfinishedTask(cable.sid)
        self.assertEqual(resume.loadedStageTaskId, loaded_sid)
        self.assertEqual(resume.detail, loaded_projection)

        controller.is_busy = False
        ws._stage = "driver_mapping"
        ws.loadUnfinishedTask(cable.sid)
        self.assertEqual(resume.loadedStageTaskId, loaded_sid)
        self.assertEqual(resume.detail, loaded_projection)

        ws._stage = "cable_loss"
        ws._selector_context = (
            "run-that-does-not-match",
            "cable_loss",
            ws._current_resume_mode(),
            ws._load_generation,
        )
        ws.loadUnfinishedTask(cable.sid)
        self.assertEqual(resume.loadedStageTaskId, loaded_sid)

        ws._selector_context = (
            ws.coordinator.measurement_session.current_run_id(),
            "driver_mapping",
            ws._current_resume_mode(),
            ws._load_generation,
        )
        ws.loadUnfinishedTask(other.sid)
        self.assertEqual(resume.loadedStageTaskId, loaded_sid)
        self.assertEqual(resume.detail, loaded_projection)
        self.assertEqual(page.result, loaded_page)
        self.assertEqual(disc.load_calls, [cable.sid])
        self.assertEqual(inst.calls, [])
        self.assertEqual(gate.calls, [])

        ws._selector_context = None
        ws.loadUnfinishedTask(cable.sid)
        self.assertEqual(resume.loadedStageTaskId, loaded_sid)
        self.assertEqual(resume.detail, loaded_projection)
        self.assertEqual(inst.calls, [])
        self.assertEqual(gate.calls, [])

    def test_load_unfinished_task_rejects_same_stage_task_not_in_selector_whitelist(self):
        backend = FakeStorageBackend()
        listed = make_cable_task(backend, RUN_A, name="已列出线损", path2_done=2)
        ws, controller, _wizard, inst, _mgmt, gate, disc = self._make_workspace(backend)
        resume = ws.resume_session_obj
        page = ws.cable_loss_page

        # 先正常加载一个当前阶段任务，建立共享/页面投影
        self.assertTrue(ws.openLoadSelector("cable_loss"))
        ws.picker.selectUnfinished(listed.sid)
        self.assertTrue(resume.hasLoadedTask)
        loaded_sid = resume.loadedStageTaskId
        loaded_projection = resume.detail
        loaded_page = page.result
        self.assertEqual(loaded_sid, listed.sid)

        # 重新打开选择器（只读刷新结果即白名单依据），随后才出现另一个同阶段任务
        self.assertTrue(ws.openLoadSelector("cable_loss"))
        self.assertIsNotNone(ws._selector_context)
        late = make_cable_task(backend, RUN_B, name="同阶段迟到线损", path2_done=2)
        self.assertNotIn(late.sid, ws._selector_unfinished)
        load_calls_before = list(disc.load_calls)

        # 有效 selector context 下传入同阶段但未列出的 task id：零 load、原投影保持
        ws.loadUnfinishedTask(late.sid)
        self.assertEqual(disc.load_calls, load_calls_before)
        self.assertEqual(resume.loadedStageTaskId, loaded_sid)
        self.assertEqual(resume.detail, loaded_projection)
        self.assertEqual(page.result, loaded_page)
        self.assertEqual(inst.calls, [])
        self.assertEqual(gate.calls, [])

        # 选择器回调路径同样拒绝未列出 sid
        self.assertTrue(ws.openLoadSelector("cable_loss"))
        late2 = make_cable_task(
            backend, "20261224T050000Z_55667788", name="同阶段伪造线损", path2_done=2
        )
        self.assertNotIn(late2.sid, ws._selector_unfinished)
        load_calls_before = list(disc.load_calls)
        ws._selector_unfinished_selected(late2.sid)
        self.assertEqual(disc.load_calls, load_calls_before)
        self.assertEqual(resume.loadedStageTaskId, loaded_sid)
        self.assertEqual(resume.detail, loaded_projection)
        self.assertEqual(page.result, loaded_page)
        self.assertEqual(inst.calls, [])
        self.assertEqual(gate.calls, [])

    def test_invalid_selector_option_key_rejects_without_opening_file_picker(self):
        backend = FakeStorageBackend()
        driver = make_driver_task(backend, RUN_A, name="驱放", partial_freq_done_targets=1)
        ws, controller, _wizard, inst, _mgmt, gate, _disc = self._make_workspace(backend)
        ws._stage = "driver_mapping"
        page = ws.driver_mapping_page
        before = page.cable_loss_selection
        self.assertTrue(ws.openLoadSelector("driver_mapping"))
        with patch.object(ws.picker, "open", wraps=ws.picker.open) as picker_open:
            ws.picker.selectOption("cable_loss")  # 全局有效但本阶段 options 不含
            self.assertIsNone(ws._pending_result)
            self.assertFalse(picker_open.called)
            self.assertEqual(page.cable_loss_selection, before)

            # 每次无效选择都会关闭选择器；重开后再验证本阶段完整结果选项
            self.assertTrue(ws.openLoadSelector("driver_mapping"))
            context = ws._selector_context
            keys = ws._selector_keys
            ws.picker.selectOption("driver_mapping")  # 本阶段完整结果，打开文件选择器
            self.assertIsNotNone(ws._pending_result)
            ws.picker.cancel()
            self.assertIsNone(ws._pending_result)
            self.assertEqual(page.cable_loss_selection, before)
            picker_open.reset_mock()
            self.assertFalse(picker_open.called)

            self.assertTrue(ws.openLoadSelector("driver_mapping"))
            context = ws._selector_context
            keys = ws._selector_keys
            ws.picker.selectOption("forged_key")
            self.assertIsNone(ws._pending_result)
            self.assertFalse(picker_open.called)

            # 伪造/迟到直接回调也不能借全局 key 表打开文件选择器
            ws._selector_context = context
            ws._selector_keys = keys
            ws._selector_option_selected("amplifier_cable_loss")
            self.assertIsNone(ws._pending_result)
            self.assertFalse(picker_open.called)

            # 有效当前上下文选项才打开文件选择器
            ws._selector_context = context
            ws._selector_keys = keys
            ws._selector_option_selected("driver_cable_loss")
            self.assertIsNotNone(ws._pending_result)
            self.assertTrue(picker_open.called)
        if ws._pending_result is not None:
            ws.picker.cancel()
        self.assertEqual(page.cable_loss_selection, before)
        self.assertEqual(inst.calls, [])
        self.assertEqual(gate.calls, [])

    def test_cable_loss_full_result_without_digest_is_rejected_and_page_unchanged(self):
        from presentation.qt.measurement_state import MeasurementStatus
        from presentation.qt.stage_result_loading import load_cable_loss_result
        from application.dto.measurement_results import CableLossRow, CableLossMeasurementResult

        result = CableLossMeasurementResult(
            run_id="run-a",
            measurement_id="cable_loss_" + "a" * 32,
            status=MeasurementStatus.COMPLETED,
            points=(CableLossRow(frequency_ghz="2.4", cable_losses={"cable1": 0.1}),),
        )
        page = Mock()
        page.show_loaded_result = Mock()
        page.current_result = "existing-projection"
        adopt = Mock()
        logs = []
        query = Mock()
        query.load_stage_result.return_value = SimpleNamespace(
            result_id="stage::cable_loss::missing-digest",
            filename="cable.json",
            result=result,
            sha256=None,
            size_bytes=None,
        )
        window = SimpleNamespace(
            coordinator=SimpleNamespace(
                measurement_session=SimpleNamespace(
                    current_result_query=lambda: query,
                    current_result_paths=lambda: SimpleNamespace(cable_loss_results_dir="."),
                    current_run_id=lambda: "run-a",
                    adopt_external_stage_result=adopt,
                )
            ),
            add_log_message=logs.append,
            cable_loss_page=page,
        )
        load_cable_loss_result(window, "cable.json")
        adopt.assert_not_called()
        page.show_loaded_result.assert_not_called()
        self.assertEqual(page.current_result, "existing-projection")
        self.assertTrue(any("缺少文件摘要" in item for item in logs), logs)


if __name__ == "__main__":
    unittest.main()
