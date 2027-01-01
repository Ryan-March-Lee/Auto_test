"""步骤 10 收尾：运行协调器的安全清理契约与配置页窄接口。

覆盖三件事：

1. 端口清理结果必须结构化：``close_all()`` 返回的错误列表不能被当成成功，
   失败端口进入未决清理清单（引用不丢）并可重试。
2. 运行切换只有在旧端口确实释放后才提交；否则保持当前运行不变并明确告警。
3. 协调器只通过 ``TestConfigurationPagePort`` 与配置页交互，不读取控件；
   缺少用户可见反馈回调时在构造阶段失败，不允许失败路径静默。
"""

import atexit
import copy
import itertools
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from application.dto.configuration_migration import (
    ConfigurationMigrationOutcome,
    ConfigurationMigrationPreview,
    ConfigurationMigrationSourceKind,
)
from application.ports.configuration_snapshots import ConfigurationSaveOutcome
from domain.run.models import RunStatus, default_manifest
from presentation.qt.application_coordinator import (
    ApplicationCoordinator,
    TestConfigurationPagePort,
)
from presentation.qt.config_projection import ConfigBackfillError
from presentation.qt.measurement_state import MeasurementKind, MeasurementStatus
from presentation.qt.run_flow_state import RunFlowState
from tests.support.runtime_factories import coordinator_factory_kwargs

RUN_ID = "20261027T101500Z_c0ffee01"

# 替身需要的真实运行目录统一放在进程级临时根下，退出时显式清理，避免垃圾回收时
# 隐式删除临时目录而触发 ResourceWarning。
_RUN_REPOSITORY_ROOT = tempfile.TemporaryDirectory(prefix="coordinator-runs-")
atexit.register(_RUN_REPOSITORY_ROOT.cleanup)
_RUN_REPOSITORY_IDS = itertools.count(1)


class _OkPort:
    """可正常关闭的端口替身。"""

    def __init__(self):
        self.close_calls = 0

    def close_all(self, *, close_rf=False):
        self.close_calls += 1
        return []


class _FailingPort:
    """关闭返回逐项错误的端口替身（模拟 RF 未确认关闭）。"""

    def __init__(self, *messages):
        self.errors = [RuntimeError(message) for message in messages or ("RF 未确认关闭",)]
        self.close_calls = 0

    def close_all(self, *, close_rf=False):
        self.close_calls += 1
        return list(self.errors)


class _FlakyPort:
    """第一次关闭失败、重试成功的端口替身。"""

    def __init__(self):
        self.attempts = 0

    def close_all(self, *, close_rf=False):
        self.attempts += 1
        return [RuntimeError("电源仍在输出")] if self.attempts == 1 else []


class _SettlingPort:
    """带阶段结算入口的端口替身：成功时可复用，失败时仍能完整关闭。"""

    def __init__(self, *, settle_error=None, close_errors=()):
        self.end_stage_calls = 0
        self.close_calls = 0
        self._settle_error = settle_error
        self._close_errors = list(close_errors)

    def end_stage(self, *, timeout_s=30.0):
        self.end_stage_calls += 1
        if self._settle_error is not None:
            raise self._settle_error

    def close_all(self, *, close_rf=False):
        self.close_calls += 1
        return list(self._close_errors)


class _Page:
    """配置页端口替身：记录协调器传入的基线与回填内容。"""

    def __init__(self, *, valid=True, driver_mode=False, apply_error=None):
        self._valid = valid
        self._driver_mode = driver_mode
        self._apply_error = apply_error
        self.config = {}
        self.bases = []
        self.applied = []
        self.statuses = []
        self.simulation_modes = []
        self.read_only_reasons = []

    def validate(self):
        return self._valid

    def build_config(self, base=None):
        self.bases.append(base)
        return dict(base or {})

    def apply_config(self, config):
        if self._apply_error is not None:
            raise self._apply_error
        self.applied.append(config)
        self.config = dict(config)

    def set_run_status(self, text):
        self.statuses.append(text)

    def set_simulation_mode(self, active, reason=None):
        self.simulation_modes.append((bool(active), reason))

    def set_read_only(self, reason):
        self.read_only_reasons.append(reason)
        self.read_only = reason

    def driver_mode_requested(self):
        return self._driver_mode


class _RunRepository:
    """运行仓储替身：提供真实存在的运行目录与 manifest，只记录底层删除。

    撤销用例只在运行目录真实存在时读取 manifest，因此替身在 ``layout()`` 里准备好
    目录并生成对应 ``status`` 的 manifest；“是否允许撤销”仍由
    ``application.run_service.discard_unstarted_run`` 判断，替身不复制这条规则。
    """

    def __init__(self, *, status=RunStatus.CREATED):
        self.root = Path(_RUN_REPOSITORY_ROOT.name) / f"runs-{next(_RUN_REPOSITORY_IDS)}"
        self.status = status
        self.discarded = []
        self._manifests = {}

    def layout(self, run_id):
        directory = self.root / run_id
        directory.mkdir(parents=True, exist_ok=True)
        self._manifests.setdefault(
            run_id, default_manifest(run_id, status=self.status)
        )
        return SimpleNamespace(run_id=run_id, run_directory=directory)

    def load_manifest(self, run_id):
        manifest = self._manifests.get(run_id)
        if manifest is None:
            raise FileNotFoundError(f"运行不存在: {run_id}")
        return manifest

    def discard_run(self, run_id, *, expected_manifest=None):
        if expected_manifest is not None and expected_manifest != self.load_manifest(run_id):
            raise ValueError("删除基线已过期")
        self.discarded.append(run_id)
        directory = self.root / run_id
        if directory.is_dir():
            shutil.rmtree(directory)
        return run_id


def _coordinator(*, page=None, controller=None, service=None, **overrides):
    messages = overrides.pop("messages", [])
    warnings = overrides.pop("warnings", [])
    errors = overrides.pop("errors", [])
    runtime = coordinator_factory_kwargs(**overrides)
    coordinator = ApplicationCoordinator(
        log=messages.append,
        warn=lambda title, message: warnings.append((title, message)),
        error=errors.append,
        gui_data_service=service or MagicMock(),
        controller=controller or MagicMock(),
        config_path=Path("config.json"),
        **runtime,
    )
    if page is not None:
        coordinator.bind_test_config_page(page)
    coordinator.messages = messages
    coordinator.warnings = warnings
    coordinator.errors = errors
    return coordinator


class PortCleanupContractTests(unittest.TestCase):
    def _terminal_settlement(self, run_id="run-a"):
        from types import SimpleNamespace
        from application.lifecycle.measurement_runtime import (
            MeasurementLaunchIdentity,
            MeasurementTerminalFact,
            MeasurementTerminalSettlement,
        )

        report = SimpleNamespace(
            run_id=run_id, stage="cable_loss",
            stage_task_id=f"{run_id}:cable_loss", attempt_id=1,
        )
        fact = MeasurementTerminalFact(
            mode="formal", run_id=run_id, stage="cable_loss",
            stage_task_id=f"{run_id}:cable_loss", attempt_id=1,
            outcome="stopped", reason="用户停止", stop_report=report,
            cleanup_record=object(), attempt_end_confirmed=True,
            output_closed=True, cleanup_succeeded=True,
        )
        launch = MeasurementLaunchIdentity(
            mode="formal", run_id=run_id, stage="cable_loss",
            stage_task_id=f"{run_id}:cable_loss", attempt_id=1,
        )
        return MeasurementTerminalSettlement(
            stage="cable_loss", fact=fact, thread_exited=True,
            port_released=None, launch=launch,
        )

    def test_terminal_settlement_merges_thread_exit_and_port_release_for_observer(self):
        controller = MagicMock()
        controller.current_worker = None
        coordinator = _coordinator(controller=controller)
        seen = []
        coordinator.add_terminal_settlement_observer(seen.append)

        settlement = self._terminal_settlement()
        coordinator._on_measurement_terminal_settled(settlement)

        self.assertEqual(len(seen), 1)
        final = seen[0]
        self.assertTrue(final.thread_exited)
        self.assertTrue(final.port_released)
        self.assertEqual(final.gaps(), ())
        self.assertIs(coordinator.last_terminal_settlement(), final)

    def test_terminal_settlement_adopted_unreleased_port_blocks_resume(self):
        port = _FlakyPort()
        worker = SimpleNamespace(unreleased_port=port)
        controller = MagicMock()
        controller.current_worker = worker
        coordinator = _coordinator(controller=controller)
        seen = []
        coordinator.add_terminal_settlement_observer(seen.append)

        coordinator._on_measurement_terminal_settled(self._terminal_settlement())

        self.assertEqual(len(seen), 1)
        final = seen[0]
        self.assertFalse(final.port_released)
        self.assertIn("端口释放未确认", final.gaps())
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)

    def test_terminal_settlement_preserves_unconfirmed_thread_exit_without_release(self):
        from dataclasses import replace

        port = _OkPort()
        controller = MagicMock()
        controller.current_worker = None
        controller.is_busy = True
        controller.state.kind = MeasurementKind.CABLE_LOSS
        controller.state.status = MeasurementStatus.CANCELLED
        controller.state.is_active = True
        coordinator = _coordinator(controller=controller)
        coordinator.instrument_ctrl = port
        seen = []
        coordinator.add_terminal_settlement_observer(seen.append)

        settlement = replace(self._terminal_settlement(), thread_exited=False)
        coordinator._on_measurement_terminal_settled(settlement)

        self.assertEqual(len(seen), 1)
        final = seen[0]
        self.assertFalse(final.thread_exited, "不得把未确认的线程退出改写为 True")
        self.assertFalse(final.port_released)
        self.assertEqual(port.close_calls, 0, "线程退出未确认时不得释放端口")
        self.assertIs(coordinator.instrument_ctrl, port)
        self.assertIn("线程退出未确认", final.gaps())
        self.assertIn("端口释放未确认", final.gaps())

    def test_terminal_settlement_port_release_failure_blocks_resume(self):
        port = _FailingPort("RF 未确认关闭")
        controller = MagicMock()
        controller.current_worker = None
        controller.is_busy = False
        controller.state.kind = MeasurementKind.CABLE_LOSS
        controller.state.status = MeasurementStatus.FAILED
        controller.state.is_active = False
        coordinator = _coordinator(controller=controller)
        coordinator.instrument_ctrl = port
        seen = []
        coordinator.add_terminal_settlement_observer(seen.append)

        coordinator._on_measurement_terminal_settled(self._terminal_settlement())

        self.assertEqual(len(seen), 1)
        final = seen[0]
        self.assertTrue(final.thread_exited)
        self.assertFalse(final.port_released)
        self.assertIn("端口释放未确认", final.gaps())
        self.assertEqual(port.close_calls, 1)
        self.assertTrue(coordinator.has_unreleased_ports())
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)

    def test_measurement_worker_cleanup_failure_is_adopted_for_manual_retry(self):
        port = _FlakyPort()
        self.assertTrue(port.close_all(close_rf=True))
        worker = SimpleNamespace(unreleased_port=port)
        controller = MagicMock()
        controller.current_worker = worker
        coordinator = _coordinator(controller=controller)

        coordinator._on_measurement_worker_error("应用用例构造失败")

        self.assertIsNone(worker.unreleased_port)
        self.assertTrue(coordinator.has_unreleased_ports())
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.assertTrue(coordinator.retry_unreleased_ports())
        self.assertFalse(coordinator.has_unreleased_ports())
        self.assertEqual(port.attempts, 2)

    def test_borrowed_resume_worker_port_is_never_adopted_or_closed_by_retry(self):
        port = _FlakyPort()
        worker = SimpleNamespace(
            is_resume_worker=True,
            owns_measurement_port=False,
            unreleased_port=port,
        )
        controller = MagicMock()
        controller.current_worker = worker
        coordinator = _coordinator(controller=controller)

        coordinator._on_measurement_worker_error("借入会话失败")

        self.assertIsNone(worker.unreleased_port)
        self.assertFalse(coordinator.has_unreleased_ports())
        self.assertIsNot(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.assertTrue(coordinator.retry_unreleased_ports())
        self.assertEqual(port.attempts, 0, "借入/注入外部会话端口不得被 retry cleanup 关闭")

        # 终态结算路径同样不得收管借入端口。
        worker.unreleased_port = port
        coordinator._on_measurement_terminal_settled(self._terminal_settlement())
        self.assertIsNone(worker.unreleased_port)
        self.assertFalse(coordinator.has_unreleased_ports())
        self.assertEqual(port.attempts, 0)

    def test_owned_resume_worker_cleanup_failure_locks_until_retry_actually_releases(self):
        port = _FlakyPort()
        worker = SimpleNamespace(
            is_resume_worker=True,
            owns_measurement_port=True,
            unreleased_port=port,
        )
        controller = MagicMock()
        controller.current_worker = worker
        coordinator = _coordinator(controller=controller)

        coordinator._on_measurement_worker_error("拥有端口清理失败")

        self.assertIsNone(worker.unreleased_port)
        self.assertTrue(coordinator.has_unreleased_ports())
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        # 第一次重试真实关闭仍失败：必须继续锁住并保留未决端口。
        self.assertFalse(coordinator.retry_unreleased_ports())
        self.assertTrue(coordinator.has_unreleased_ports())
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.assertEqual(port.attempts, 1)
        # 第二次真实关闭全部成功后才解除。
        self.assertTrue(coordinator.retry_unreleased_ports())
        self.assertFalse(coordinator.has_unreleased_ports())
        self.assertIsNot(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.assertEqual(port.attempts, 2)

    def test_real_worker_signal_chain_adopts_port_before_controller_cleanup(self):
        import os

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication

        from presentation.qt.measurement_controller import MeasurementController
        from presentation.qt.measurement_controller_contract import MeasurementCommand
        from presentation.qt.workers import AmplifierWorker
        from tests.contract_doubles import contract_run
        from tests.support.qt_cleanup import flush_deferred_deletes

        app = QApplication.instance() or QApplication([])
        port = _FlakyPort()

        def fail_construction(**_kwargs):
            primary = RuntimeError("application construction failed")
            primary.unreleased_port = port
            raise primary

        worker = AmplifierWorker(
            prepared_run=contract_run(),
            measurement_factory=fail_construction,
        )
        controller = MeasurementController(
            {MeasurementKind.AMPLIFIER: lambda *_args, **_kwargs: worker},
            lambda: "config.json",
            measurement_port=port,
        )
        coordinator = _coordinator(controller=controller)
        adoption_observed = []
        controller.signals.thread_finished.connect(
            lambda: adoption_observed.append(coordinator.has_unreleased_ports())
        )
        try:
            self.assertTrue(
                controller.start_amplifier(
                    MeasurementCommand("config.json", contract_run())
                )
            )
            deadline = time.monotonic() + 5.0
            while controller.is_busy or not coordinator.has_unreleased_ports():
                if time.monotonic() >= deadline:
                    break
                QTest.qWait(10)

            self.assertFalse(controller.is_busy)
            self.assertIsNone(controller.current_worker)
            self.assertEqual(adoption_observed, [True])
            self.assertEqual(coordinator.unreleased_port_count(), 1)
            self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self.assertFalse(coordinator.retry_unreleased_ports())
            self.assertTrue(coordinator.retry_unreleased_ports())
            self.assertFalse(coordinator.has_unreleased_ports())
            self.assertEqual(port.attempts, 2)
        finally:
            controller.shutdown(5000)
            app.processEvents()
            flush_deferred_deletes()

    def test_release_success_clears_the_port(self):
        coordinator = _coordinator()
        port = _OkPort()
        coordinator.instrument_ctrl = port

        self.assertTrue(coordinator.release_instrument_port())

        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertEqual(port.close_calls, 1)
        self.assertFalse(coordinator.has_unreleased_ports())

    def test_release_refuses_while_a_completed_worker_still_owns_the_port(self):
        coordinator = _coordinator()
        port = _OkPort()
        coordinator.instrument_ctrl = port
        coordinator.controller.state.is_active = False
        coordinator.controller.is_busy = True

        self.assertFalse(coordinator.release_instrument_port())
        self.assertFalse(coordinator.release_instrument_for_new_run())
        self.assertIs(coordinator.instrument_ctrl, port)
        self.assertEqual(port.close_calls, 0)

    def test_release_failure_keeps_the_reference_for_retry(self):
        coordinator = _coordinator()
        port = _FailingPort("RF 未确认关闭", "电源仍在输出")
        coordinator.instrument_ctrl = port

        self.assertFalse(coordinator.release_instrument_port())

        # 端口已不可用于测量，但引用必须留在未决清单里，绝不静默丢弃。
        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertTrue(coordinator.has_unreleased_ports())
        self.assertEqual(coordinator.unreleased_port_count(), 1)
        self.assertTrue(
            any(
                "仪器清理失败" in message and "电源仍在输出" in message
                for message in coordinator.messages
            )
        )

    def test_repeated_failures_do_not_duplicate_the_retry_entry(self):
        coordinator = _coordinator()
        port = _FailingPort()
        coordinator.instrument_ctrl = port
        coordinator.release_instrument_port()

        coordinator.instrument_ctrl = port
        coordinator.release_instrument_port()

        self.assertEqual(coordinator.unreleased_port_count(), 1)

    def test_retry_clears_a_recovered_port(self):
        coordinator = _coordinator()
        port = _FlakyPort()
        coordinator.instrument_ctrl = port
        self.assertFalse(coordinator.release_instrument_port())
        self.assertTrue(coordinator.has_unreleased_ports())

        self.assertTrue(coordinator.retry_unreleased_ports())

        self.assertFalse(coordinator.has_unreleased_ports())
        self.assertEqual(port.attempts, 2)

    def test_retry_keeps_still_failing_ports(self):
        coordinator = _coordinator()
        coordinator.instrument_ctrl = _FailingPort()
        coordinator.release_instrument_port()

        self.assertFalse(coordinator.retry_unreleased_ports())

        self.assertTrue(coordinator.has_unreleased_ports())
        self.assertTrue(
            any("未决仪器清理仍失败" in message for message in coordinator.messages)
        )

    def test_retry_held_power_shutdown_precedes_close_and_failure_keeps_the_port(self):
        class _HeldPort:
            def __init__(self):
                self.calls = []
                self.fail_recovery = True

            def retry_held_power_shutdown(self):
                self.calls.append("retry_held")
                if self.fail_recovery:
                    raise RuntimeError("供电保持联锁未解除")

            def close_all(self, *, close_rf=False):
                self.calls.append(("close_all", close_rf))
                return []

        coordinator = _coordinator()
        port = _HeldPort()
        coordinator._remember_unreleased_port(port)
        coordinator._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)

        self.assertFalse(coordinator.retry_unreleased_ports())
        self.assertEqual(port.calls, ["retry_held"])
        self.assertTrue(coordinator.has_unreleased_ports())
        self.assertTrue(any("供电保持联锁未解除" in message for message in coordinator.messages))

        port.fail_recovery = False
        self.assertTrue(coordinator.retry_unreleased_ports())
        self.assertEqual(port.calls, ["retry_held", "retry_held", ("close_all", True)])
        self.assertFalse(coordinator.has_unreleased_ports())

    def test_stop_instrument_worker_clears_reference_only_after_stop(self):
        coordinator = _coordinator()
        worker = MagicMock()
        worker.unreleased_port = None
        worker.wait.return_value = False
        coordinator.instrument_worker = worker

        self.assertFalse(coordinator.stop_instrument_worker(5000))
        self.assertIs(coordinator.instrument_worker, worker)

        worker.wait.return_value = True
        self.assertTrue(coordinator.stop_instrument_worker(5000))
        self.assertIsNone(coordinator.instrument_worker)

    def test_stop_instrument_worker_adopts_an_unconfirmed_port_before_forgetting_it(self):
        coordinator = _coordinator()
        worker = MagicMock()
        port = _FailingPort("RF 未确认关闭")
        worker.unreleased_port = port
        worker.wait.return_value = True
        coordinator.instrument_worker = worker

        self.assertTrue(coordinator.stop_instrument_worker(5000))

        # 线程引用可以清掉，但它未能确认关闭的端口必须先进入未决清理清单。
        self.assertIsNone(coordinator.instrument_worker)
        self.assertIsNone(worker.unreleased_port)
        self.assertTrue(coordinator.has_unreleased_ports())
        self.assertEqual(coordinator.unreleased_port_count(), 1)


class PortHandoffTests(unittest.TestCase):
    def test_accept_controller_injects_port_and_reports_clean_handoff(self):
        controller = MagicMock()
        coordinator = _coordinator(controller=controller)
        port = _OkPort()

        self.assertTrue(coordinator.accept_instrument_controller(port))

        self.assertIs(coordinator.instrument_ctrl, port)
        controller.set_measurement_port.assert_called_once_with(port)

    def test_accept_controller_refuses_to_overwrite_an_unreleased_old_port(self):
        coordinator = _coordinator()
        old_port = _FailingPort()
        coordinator.instrument_ctrl = old_port
        new_port = _OkPort()

        self.assertFalse(coordinator.accept_instrument_controller(new_port))

        # 交接只负责新端口：旧端口必须先由最终化释放步骤处理，不能在这里被静默覆盖；
        # 被拒绝的新端口已经打开，必须当场关闭，避免泄漏。
        self.assertIs(coordinator.instrument_ctrl, old_port)
        self.assertEqual(old_port.close_calls, 0)
        self.assertEqual(new_port.close_calls, 1)
        self.assertTrue(
            any("拒绝覆盖" in message for message in coordinator.messages)
        )


class RunSwitchRequiresCleanReleaseTests(unittest.TestCase):
    def _page(self):
        page = _Page()
        page.config = {}
        return page

    def test_pending_run_is_not_created_when_the_old_port_cannot_be_released(self):
        page = self._page()
        coordinator = _coordinator(page=page)
        previous_run = object()
        coordinator.prepared_run = previous_run
        coordinator.instrument_ctrl = _FailingPort()
        coordinator.update_configuration_from_ui = MagicMock()

        prepared = SimpleNamespace(run_id=RUN_ID, run_directory=Path("runs") / RUN_ID)
        with patch.object(
            coordinator._finalization._run_preparation, "prepare",
            return_value=prepared,
        ) as create:
            result = coordinator.prepare_pending_run()

        self.assertIsNone(result)
        create.assert_not_called()
        self.assertIs(coordinator.prepared_run, previous_run)
        self.assertIsNone(coordinator._pending_run)
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.assertTrue(coordinator.has_unreleased_ports())
        self.assertTrue(
            any("未能安全释放" in message for message in coordinator.messages)
        )
        self.assertTrue(
            any(title == "最终化未生效" for title, _message in coordinator.warnings)
        )

    def test_load_run_is_not_adopted_when_the_old_port_cannot_be_released(self):
        page = self._page()
        coordinator = _coordinator(page=page)
        previous_run = object()
        coordinator.prepared_run = previous_run
        coordinator.instrument_ctrl = _FailingPort()

        prepared = SimpleNamespace(
            run_id=RUN_ID,
            run_directory=Path("runs") / RUN_ID,
            hardware_config={"test_frequencies": [2.4]},
        )
        with patch.object(
            coordinator._finalization._run_preparation, "load",
            return_value=prepared,
        ):
            result = coordinator.load_prepared_run(RUN_ID)

        self.assertIsNone(result)
        self.assertIs(coordinator.prepared_run, previous_run)
        self.assertTrue(coordinator.has_unreleased_ports())
        self.assertTrue(
            any(title == "重新打开执行会话未生效" for title, _message in coordinator.warnings)
        )


class _RecordingWorker:
    """只记录启动的连接 worker 替身（协调器测试不启动真实 QThread）。"""

    def __init__(self, run):
        self.run = run
        self.started = False

    def start(self):
        self.started = True

    def isRunning(self):
        return False

    def stop(self):
        pass

    def wait(self, _timeout_ms):
        return True


def _prepared_run(repository=None):
    repository = repository or _RunRepository()
    layout = repository.layout(RUN_ID)
    return SimpleNamespace(
        run_id=RUN_ID,
        run_directory=layout.run_directory,
        run_repository=repository,
        hardware_connection_path=lambda: Path("frozen-hardware.json"),
    )


class ConnectionWorkerStartFailureTests(unittest.TestCase):
    def test_binding_failure_clears_worker_and_thread_lifecycle(self):
        worker = _RecordingWorker(_prepared_run())
        coordinator = _coordinator(instrument_worker_factory=lambda _run: worker)
        coordinator._set_state(RunFlowState.FINALIZING)

        def fail_bind(_worker):
            raise RuntimeError("bind failed")

        self.assertFalse(coordinator._finalization._start_connection_worker(_prepared_run(), fail_bind))
        self.assertIsNone(coordinator.instrument_worker)
        self.assertIsNone(coordinator._connection_cleanup)
        self.assertIsNone(coordinator._connection_thread_lifecycle)
        self.assertFalse(worker.started)
        self.assertTrue(any("bind failed" in message for _title, message in coordinator.warnings))

    def test_start_failure_clears_worker_and_thread_lifecycle(self):
        worker = _RecordingWorker(_prepared_run())

        def fail_start():
            raise RuntimeError("start failed")

        worker.start = fail_start
        cleanups = []
        coordinator = _coordinator(instrument_worker_factory=lambda _run: worker)
        coordinator._set_state(RunFlowState.FINALIZING)
        self.assertFalse(coordinator._finalization._start_connection_worker(
            _prepared_run(), lambda _worker: lambda: cleanups.append("cleanup")
        ))
        self.assertIsNone(coordinator.instrument_worker)
        self.assertIsNone(coordinator._connection_cleanup)
        self.assertIsNone(coordinator._connection_thread_lifecycle)
        self.assertEqual(cleanups, ["cleanup"])

    def test_invalid_binding_cleanup_is_rejected_before_start(self):
        worker = _RecordingWorker(_prepared_run())
        coordinator = _coordinator(instrument_worker_factory=lambda _run: worker)
        coordinator._set_state(RunFlowState.FINALIZING)

        self.assertFalse(coordinator._finalization._start_connection_worker(
            _prepared_run(), lambda _worker: object()
        ))

        self.assertFalse(worker.started)
        self.assertIsNone(coordinator.instrument_worker)
        self.assertIsNone(coordinator._connection_cleanup)
        self.assertIsNone(coordinator._connection_thread_lifecycle)
        self.assertTrue(any("cleanup" in message for _title, message in coordinator.warnings))

    def test_thread_binding_failure_uses_the_same_worker_cleanup(self):
        worker = _RecordingWorker(_prepared_run())
        coordinator = _coordinator(instrument_worker_factory=lambda _run: worker)
        coordinator._set_state(RunFlowState.FINALIZING)

        with patch(
            "presentation.qt.instrument_worker_manager.WorkerLifecycleCoordinator.bind",
            side_effect=RuntimeError("thread bind failed"),
        ):
            self.assertFalse(coordinator._finalization._start_connection_worker(_prepared_run()))

        self.assertFalse(worker.started)
        self.assertIsNone(coordinator.instrument_worker)
        self.assertIsNone(coordinator._connection_cleanup)
        self.assertIsNone(coordinator._connection_thread_lifecycle)

    def test_reconnect_entries_keep_the_committed_run_after_start_failure(self):
        for entry in ("connect_instruments", "_start_reconnect"):
            with self.subTest(entry=entry):
                run = _prepared_run()
                worker = _RecordingWorker(run)

                def fail_start():
                    raise RuntimeError("start failed")

                worker.start = fail_start
                coordinator = _coordinator(instrument_worker_factory=lambda _run: worker)
                coordinator.prepared_run = run
                coordinator._set_state(RunFlowState.RECONNECT_REQUIRED)

                owner = coordinator if entry == "connect_instruments" else coordinator._finalization
                started = getattr(owner, entry)(lambda _worker: lambda: None)

                self.assertFalse(started)
                self.assertIs(coordinator.prepared_run, run)
                self.assertIsNone(coordinator._pending_run)
                self.assertIsNone(coordinator.instrument_worker)
                self.assertIsNone(coordinator._connection_cleanup)
                self.assertIsNone(coordinator._connection_thread_lifecycle)
                self.assertFalse(coordinator._reconnecting)
                self.assertEqual(coordinator.state, RunFlowState.RECONNECT_REQUIRED)

    def test_cleanup_failure_keeps_resources_for_retry_without_masking_start_failure(self):
        for error_type in (RuntimeError, OSError):
            with self.subTest(cleanup_error=error_type.__name__):
                worker = _RecordingWorker(_prepared_run())
                cleanup_calls = []

                def fail_start():
                    raise RuntimeError("start failed")

                def flaky_cleanup():
                    cleanup_calls.append("cleanup")
                    if len(cleanup_calls) == 1:
                        raise error_type("cleanup failed")

                worker.start = fail_start
                coordinator = _coordinator(instrument_worker_factory=lambda _run: worker)
                coordinator._set_state(RunFlowState.FINALIZING)

                self.assertFalse(coordinator._finalization._start_connection_worker(
                    _prepared_run(), lambda _worker: flaky_cleanup
                ))

                self.assertIs(coordinator.instrument_worker, worker)
                self.assertTrue(coordinator._connection_cleanup_pending)
                self.assertIsNotNone(coordinator._connection_cleanup)
                self.assertIsNotNone(coordinator._connection_thread_lifecycle)
                self.assertIsNone(coordinator._connection_thread_lifecycle.thread_signal)
                self.assertTrue(any("start failed" in message for _title, message in coordinator.warnings))
                self.assertTrue(any("cleanup failed" in message for message in coordinator.messages))

                # 失败资源未被新连接覆盖；停止入口重试成功后才允许释放。
                self.assertFalse(coordinator._finalization._start_connection_worker(_prepared_run()))
                self.assertIs(coordinator.instrument_worker, worker)
                self.assertTrue(coordinator.stop_instrument_worker(5000))
                self.assertEqual(cleanup_calls, ["cleanup", "cleanup"])
                self.assertIsNone(coordinator.instrument_worker)
                self.assertFalse(coordinator._connection_cleanup_pending)
                self.assertIsNone(coordinator._connection_cleanup)
                self.assertIsNone(coordinator._connection_thread_lifecycle)

    def test_new_connection_cleans_a_finished_worker_before_replacing_it(self):
        old_worker = _RecordingWorker(_prepared_run())
        new_worker = _RecordingWorker(_prepared_run())
        cleanups = []
        workers = iter((new_worker,))
        coordinator = _coordinator(instrument_worker_factory=lambda _run: next(workers))
        coordinator.instrument_worker = old_worker
        coordinator._connection_cleanup = lambda: cleanups.append("old cleanup")

        self.assertTrue(coordinator._finalization._start_connection_worker(
            _prepared_run(), lambda _worker: lambda: cleanups.append("new cleanup")
        ))

        self.assertEqual(cleanups, ["old cleanup"])
        self.assertIs(coordinator.instrument_worker, new_worker)
        self.assertTrue(new_worker.started)
        self.assertFalse(coordinator._connection_cleanup_pending)


class FinalizationTransactionTests(unittest.TestCase):
    """最终化事务：保存、释放、冻结、提交与失败补偿是同一套可验证步骤。"""

    def _finalization_coordinator(self, *, page=None, controller=None):
        coordinator = _coordinator(
            page=page or _Page(),
            controller=controller or MagicMock(),
            instrument_worker_factory=_RecordingWorker,
        )
        return coordinator

    def test_finalize_freezes_pending_run_without_committing_it(self):
        coordinator = self._finalization_coordinator()
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)
        prepared = _prepared_run()

        with patch.object(
            coordinator._finalization._run_preparation, "prepare",
            return_value=prepared,
        ) as create:
            self.assertTrue(coordinator.finalize_configuration())

        self.assertIs(coordinator._pending_run, prepared)
        self.assertIsNone(coordinator.prepared_run)
        self.assertIs(coordinator.state, RunFlowState.FINALIZING)
        self.assertTrue(coordinator.instrument_worker.started)
        self.assertIs(coordinator.instrument_worker.run, prepared)
        coordinator._configuration_editing.save_configuration.assert_called_once_with()
        self.assertEqual(create.call_args.kwargs["hardware_config"], coordinator.config)

    def test_validation_failure_changes_nothing(self):
        page = _Page(valid=False)
        coordinator = self._finalization_coordinator(page=page)
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)

        with patch.object(
            coordinator._finalization._run_preparation, "prepare"
        ) as create:
            self.assertFalse(coordinator.finalize_configuration())

        coordinator._configuration_editing.save_configuration.assert_not_called()
        create.assert_not_called()
        self.assertIsNone(coordinator._pending_run)
        self.assertIsNone(coordinator.instrument_worker)

    def test_save_failure_keeps_the_old_run_and_port(self):
        coordinator = self._finalization_coordinator()
        previous_run = _prepared_run()
        port = _OkPort()
        coordinator.prepared_run = previous_run
        coordinator.instrument_ctrl = port
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=False)
        coordinator._configuration_editing.last_save_error = RuntimeError("磁盘已满")

        with patch.object(
            coordinator._finalization._run_preparation, "prepare"
        ) as create:
            self.assertFalse(coordinator.finalize_configuration())

        create.assert_not_called()
        self.assertIs(coordinator.prepared_run, previous_run)
        self.assertIs(coordinator.instrument_ctrl, port)
        self.assertEqual(port.close_calls, 0)
        self.assertIsNone(coordinator._pending_run)

    def test_release_failure_enters_manual_cleanup(self):
        coordinator = self._finalization_coordinator()
        coordinator.prepared_run = _prepared_run()
        coordinator.instrument_ctrl = _FailingPort("RF 未确认关闭")
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)

        with patch.object(
            coordinator._finalization._run_preparation, "prepare"
        ) as create:
            self.assertFalse(coordinator.finalize_configuration())

        create.assert_not_called()
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.assertTrue(coordinator.has_unreleased_ports())
        self.assertIsNone(coordinator._pending_run)

    def test_connection_start_failure_compensates_pending_run_without_committing(self):
        coordinator = self._finalization_coordinator()
        repository = _RunRepository()
        prepared = _prepared_run(repository)
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)

        def fail_bind(_worker):
            raise RuntimeError("bind failed")

        with patch.object(
            coordinator._finalization._run_preparation, "prepare",
            return_value=prepared,
        ):
            self.assertFalse(coordinator.finalize_configuration(fail_bind))

        self.assertIsNone(coordinator.prepared_run)
        self.assertIsNone(coordinator._pending_run)
        self.assertIsNone(coordinator.instrument_worker)
        self.assertIsNone(coordinator._connection_cleanup)
        self.assertIsNone(coordinator._connection_thread_lifecycle)
        self.assertEqual(repository.discarded, [RUN_ID])
        self.assertEqual(coordinator.state, RunFlowState.CONFIGURING)

    def test_cleanup_failure_still_compensates_pending_run_and_can_finish_cleanup(self):
        coordinator = self._finalization_coordinator()
        repository = _RunRepository()
        prepared = _prepared_run(repository)
        cleanup_calls = []

        def fail_start():
            raise RuntimeError("start failed")

        def flaky_cleanup():
            cleanup_calls.append("cleanup")
            if len(cleanup_calls) == 1:
                raise OSError("cleanup failed")

        worker = _RecordingWorker(prepared)
        worker.start = fail_start
        coordinator._instrument_worker_factory = lambda _run: worker
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)

        with patch.object(
            coordinator._finalization._run_preparation, "prepare",
            return_value=prepared,
        ):
            self.assertFalse(coordinator.finalize_configuration(lambda _worker: flaky_cleanup))

        self.assertIsNone(coordinator.prepared_run)
        self.assertIsNone(coordinator._pending_run)
        self.assertEqual(repository.discarded, [RUN_ID])
        self.assertEqual(coordinator.state, RunFlowState.CONFIGURING)
        self.assertIs(coordinator.instrument_worker, worker)
        with patch.object(
            coordinator._finalization._run_preparation, "prepare"
        ) as create:
            self.assertFalse(coordinator.finalize_configuration())
        create.assert_not_called()
        self.assertTrue(coordinator.stop_instrument_worker(5000))
        self.assertIsNone(coordinator.instrument_worker)
        self.assertEqual(cleanup_calls, ["cleanup", "cleanup"])

    def test_freeze_failure_after_release_requires_reconnect(self):
        coordinator = self._finalization_coordinator()
        previous_run = _prepared_run()
        port = _OkPort()
        coordinator.prepared_run = previous_run
        coordinator.instrument_ctrl = port
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)

        with patch.object(
            coordinator._finalization._run_preparation, "prepare",
            side_effect=RuntimeError("运行目录写入失败"),
        ):
            self.assertFalse(coordinator.finalize_configuration())

        self.assertEqual(port.close_calls, 1)
        self.assertIs(coordinator.prepared_run, previous_run)
        self.assertIsNone(coordinator._pending_run)
        self.assertIs(coordinator.state, RunFlowState.RECONNECT_REQUIRED)

    def test_unreleased_ports_block_a_new_finalization(self):
        coordinator = self._finalization_coordinator()
        coordinator.instrument_ctrl = _FailingPort()
        coordinator.release_instrument_port()
        self.assertTrue(coordinator.has_unreleased_ports())

        with patch.object(
            coordinator._finalization._run_preparation, "prepare"
        ) as create:
            self.assertFalse(coordinator.finalize_configuration())

        create.assert_not_called()
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)

    def test_commit_adopts_pending_run_and_port_atomically(self):
        controller = MagicMock()
        coordinator = self._finalization_coordinator(controller=controller)
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)
        prepared = _prepared_run()
        with patch.object(
            coordinator._finalization._run_preparation, "prepare",
            return_value=prepared,
        ):
            coordinator.prepare_pending_run()
        port = _OkPort()

        self.assertTrue(coordinator.commit_finalization(port))

        self.assertIs(coordinator.prepared_run, prepared)
        self.assertIsNone(coordinator._pending_run)
        self.assertIs(coordinator.instrument_ctrl, port)
        self.assertIs(coordinator.background_run, prepared)
        self.assertFalse(coordinator._pending_run_created_here)
        self.assertIs(coordinator.state, RunFlowState.CONNECTED)
        controller.set_measurement_port.assert_called_once_with(port)

    def test_late_commit_closes_the_port_and_keeps_failed_cleanup_for_retry(self):
        coordinator = self._finalization_coordinator()
        current_run = _prepared_run()
        current_port = _OkPort()
        coordinator._set_state(RunFlowState.FINALIZING)
        coordinator._stage_pending_run(current_run, created_here=False)
        self.assertTrue(coordinator.commit_finalization(current_port))
        late_port = _FailingPort("RF 未确认关闭")

        self.assertFalse(coordinator.commit_finalization(late_port))

        self.assertIs(coordinator.prepared_run, current_run)
        self.assertIs(coordinator.instrument_ctrl, current_port)
        self.assertEqual(current_port.close_calls, 0)
        self.assertEqual(late_port.close_calls, 1)
        self.assertTrue(coordinator.has_unreleased_ports())
        self.assertEqual(coordinator.unreleased_port_count(), 1)
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.assertTrue(any("迟到端口清理失败" in message for message in coordinator.messages))

        late_port.errors = []
        self.assertTrue(coordinator.retry_unreleased_ports())
        self.assertFalse(coordinator.has_unreleased_ports())
        self.assertIs(coordinator.state, RunFlowState.RECONNECT_REQUIRED)

    def test_cancelled_connection_never_commits_a_successful_late_port(self):
        coordinator = self._finalization_coordinator()
        previous_run = _prepared_run()
        repository = _RunRepository()
        pending = _prepared_run(repository)
        port = _OkPort()
        coordinator.prepared_run = previous_run
        coordinator.background_run = pending
        coordinator._stage_pending_run(pending, created_here=True)
        coordinator._set_state(RunFlowState.FINALIZING)
        coordinator.connection_cancelling = True

        self.assertFalse(coordinator.commit_finalization(port))

        self.assertEqual(port.close_calls, 1)
        self.assertIs(coordinator.prepared_run, previous_run)
        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertIsNone(coordinator._pending_run)
        self.assertFalse(coordinator._pending_run_created_here)
        self.assertFalse(coordinator.connection_cancelling)
        self.assertEqual(repository.discarded, [RUN_ID])
        self.assertFalse(coordinator.has_unreleased_ports())
        self.assertIs(coordinator.state, RunFlowState.RECONNECT_REQUIRED)

    def test_pending_run_is_compensated_only_after_unreleased_port_retry_succeeds(self):
        coordinator = self._finalization_coordinator()
        repository = _RunRepository()
        pending = _prepared_run(repository)
        port = _FlakyPort()
        self.assertTrue(port.close_all(close_rf=True))
        worker = SimpleNamespace(unreleased_port=port, isRunning=lambda: False)
        coordinator.instrument_worker = worker
        coordinator.background_run = pending
        coordinator._stage_pending_run(pending, created_here=True)
        coordinator._set_state(RunFlowState.FINALIZING)

        self.assertFalse(coordinator.fail_finalization("仪器连接失败"))

        self.assertIs(coordinator._pending_run, pending)
        self.assertTrue(coordinator._pending_run_created_here)
        self.assertEqual(repository.discarded, [])
        self.assertIsNone(worker.unreleased_port)
        self.assertTrue(coordinator.has_unreleased_ports())
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)

        self.assertTrue(coordinator.retry_unreleased_ports())

        self.assertEqual(repository.discarded, [RUN_ID])
        self.assertIsNone(coordinator._pending_run)
        self.assertFalse(coordinator._pending_run_created_here)
        self.assertIsNone(coordinator.background_run)
        self.assertFalse(coordinator.has_unreleased_ports())
        self.assertIs(coordinator.state, RunFlowState.CONFIGURING)

    def test_failed_connection_discards_the_unstarted_pending_run(self):
        coordinator = self._finalization_coordinator()
        repository = _RunRepository()
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)
        with patch.object(
            coordinator._finalization._run_preparation, "prepare",
            return_value=_prepared_run(repository),
        ):
            coordinator.prepare_pending_run()

        coordinator.fail_finalization("电源型号不符")

        # 连接失败不能留下可被误认为有效运行的目录。
        self.assertEqual(repository.discarded, [RUN_ID])
        self.assertIsNone(coordinator._pending_run)
        self.assertIsNone(coordinator.prepared_run)
        self.assertIs(coordinator.state, RunFlowState.CONFIGURING)

    def test_discarded_pending_run_also_clears_the_background_context(self):
        coordinator = self._finalization_coordinator()
        coordinator._set_state(RunFlowState.FINALIZING)
        pending = _prepared_run()
        coordinator._stage_pending_run(pending, created_here=True)
        coordinator.background_run = pending
        coordinator._finalization._discard_pending_run = MagicMock()

        self.assertTrue(coordinator.fail_finalization("仪器连接失败"))

        coordinator._finalization._discard_pending_run.assert_called_once_with(pending)
        self.assertIsNone(coordinator._pending_run)
        self.assertIsNone(coordinator.background_run)

    def test_compensation_keeps_a_context_established_by_a_completed_save(self):
        """保存阶段建立的上下文是借用给连接事务的，失败不能撤销那份已保存的运行。"""
        coordinator = self._finalization_coordinator()
        coordinator._set_state(RunFlowState.FINALIZING)
        saved = _prepared_run()
        coordinator.background_run = saved
        coordinator._stage_pending_run(saved, created_here=False)
        coordinator._finalization._discard_pending_run = MagicMock()

        self.assertTrue(coordinator.fail_finalization("仪器连接失败"))

        coordinator._finalization._discard_pending_run.assert_not_called()
        self.assertIs(coordinator.background_run, saved)
        self.assertIsNone(coordinator._pending_run)
        self.assertTrue(
            any("属于已完成的配置保存" in message for message in coordinator.messages)
        )

    def test_compensation_never_deletes_a_pending_run_that_is_already_current(self):
        """复用的当前运行不能再被连接失败补偿当成“未开始运行”删除。"""
        coordinator = self._finalization_coordinator()
        coordinator._set_state(RunFlowState.FINALIZING)
        run = _prepared_run()
        coordinator.prepared_run = run
        coordinator.background_run = run
        coordinator._stage_pending_run(run, created_here=True)
        coordinator._finalization._discard_pending_run = MagicMock()

        self.assertTrue(coordinator.fail_finalization("仪器连接失败"))

        coordinator._finalization._discard_pending_run.assert_not_called()
        self.assertIs(coordinator.prepared_run, run)
        self.assertIs(coordinator.background_run, run)
        self.assertIsNone(coordinator._pending_run)
        self.assertTrue(
            any("已是当前运行" in message for message in coordinator.messages)
        )

    def test_pending_run_discard_delegates_to_the_unstarted_run_use_case(self):
        """补偿只走 ``discard_unstarted_run``；“未开始”判断不在表现层重写。"""
        coordinator = self._finalization_coordinator()
        repository = MagicMock()
        pending = SimpleNamespace(run_id=RUN_ID, run_repository=repository)

        with patch(
            "presentation.qt.run_finalization.discard_unstarted_run"
        ) as discard:
            coordinator._discard_pending_run(pending)

        discard.assert_called_once_with(repository, RUN_ID)

    def test_pending_run_without_a_run_contract_is_never_deleted_blindly(self):
        coordinator = self._finalization_coordinator()
        coordinator._set_state(RunFlowState.FINALIZING)
        coordinator._stage_pending_run(
            SimpleNamespace(run_id=RUN_ID, run_directory=Path("runs") / RUN_ID),
            created_here=True,
        )

        self.assertFalse(coordinator.fail_finalization("仪器连接失败"))

        # 无法证明运行未开始就不能删除目录：保留引用并阻断后续事务。
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.assertIsNotNone(coordinator._pending_run)
        self.assertTrue(coordinator.has_pending_run())
        with patch.object(
            coordinator._finalization._run_preparation, "prepare"
        ) as create:
            self.assertFalse(coordinator.finalize_configuration())
        create.assert_not_called()

    def test_retry_abandon_discards_the_pending_run_after_manual_cleanup(self):
        coordinator = self._finalization_coordinator()
        repository = _RunRepository()
        coordinator._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
        coordinator._stage_pending_run(_prepared_run(repository), created_here=True)

        self.assertTrue(coordinator.abandon_pending_run())

        self.assertEqual(repository.discarded, [RUN_ID])
        self.assertIsNone(coordinator._pending_run)
        self.assertFalse(coordinator.has_pending_run())

    def test_abandon_failure_keeps_the_pending_run_and_manual_state(self):
        coordinator = self._finalization_coordinator()
        coordinator._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
        coordinator._stage_pending_run(_prepared_run(), created_here=True)
        coordinator._finalization._discard_pending_run = MagicMock(
            side_effect=RuntimeError("运行目录无法撤销")
        )

        self.assertFalse(coordinator.abandon_pending_run())

        self.assertIsNotNone(coordinator._pending_run)
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)

    def test_abandon_never_deletes_a_run_that_already_started(self):
        """阶段出口：已进入测量的运行永远不会被放弃流程删除。"""
        coordinator = self._finalization_coordinator()
        repository = _RunRepository(status=RunStatus.RUNNING)
        coordinator._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
        coordinator._stage_pending_run(
            _prepared_run(repository), created_here=True
        )

        self.assertFalse(coordinator.abandon_pending_run())

        self.assertEqual(repository.discarded, [])
        self.assertTrue(Path(coordinator._pending_run.run_directory).is_dir())
        self.assertTrue(coordinator.has_pending_run())
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)

    def test_abandon_refuses_while_the_connection_worker_is_running(self):
        """撤销运行目录只能在连接线程停止之后发生。"""
        coordinator = self._finalization_coordinator()
        repository = _RunRepository()
        coordinator._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
        coordinator._pending_run = _prepared_run(repository)
        worker = MagicMock()
        worker.isRunning.return_value = True
        coordinator.instrument_worker = worker

        self.assertFalse(coordinator.abandon_pending_run())

        self.assertEqual(repository.discarded, [])
        self.assertTrue(coordinator.has_pending_run())

    def test_commit_failure_compensates_pending_run_and_requires_reconnect(self):
        controller = MagicMock()
        controller.set_measurement_port.side_effect = RuntimeError("测量已启动")
        coordinator = self._finalization_coordinator(controller=controller)
        previous_run = _prepared_run()
        coordinator.prepared_run = previous_run
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)
        with patch.object(
            coordinator._finalization._run_preparation, "prepare",
            return_value=_prepared_run(),
        ):
            coordinator.prepare_pending_run()
        port = _OkPort()

        self.assertFalse(coordinator.commit_finalization(port))

        self.assertIs(coordinator.prepared_run, previous_run)
        self.assertIsNone(coordinator._pending_run)
        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertIs(coordinator.state, RunFlowState.RECONNECT_REQUIRED)
        self.assertEqual(port.close_calls, 1)

    def test_compensation_failure_blocks_further_transactions(self):
        coordinator = self._finalization_coordinator()
        coordinator.prepared_run = _prepared_run()
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)
        with patch.object(
            coordinator._finalization._run_preparation, "prepare",
            return_value=_prepared_run(),
        ):
            coordinator.prepare_pending_run()
        pending = coordinator._pending_run
        coordinator._finalization._discard_pending_run = MagicMock(
            side_effect=RuntimeError("运行目录无法撤销")
        )

        coordinator.fail_finalization("仪器连接失败")

        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.assertIs(coordinator._pending_run, pending)
        self.assertTrue(coordinator._pending_run_created_here)
        with patch.object(
            coordinator._finalization._run_preparation, "prepare"
        ) as create:
            self.assertFalse(coordinator.finalize_configuration())
        create.assert_not_called()

    def test_worker_error_never_commits_the_pending_run(self):
        coordinator = self._finalization_coordinator()
        previous_run = _prepared_run()
        coordinator.prepared_run = previous_run
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)
        with patch.object(
            coordinator._finalization._run_preparation, "prepare",
            return_value=_prepared_run(),
        ):
            coordinator.prepare_pending_run()

        coordinator.fail_finalization("电源型号不符")

        self.assertIs(coordinator.prepared_run, previous_run)
        self.assertIsNone(coordinator._pending_run)
        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertIs(coordinator.state, RunFlowState.RECONNECT_REQUIRED)

    def test_pending_run_is_invisible_to_measurement_pages(self):
        coordinator = self._finalization_coordinator()
        coordinator.test_config_page = _Page()
        coordinator._pending_run = _prepared_run()
        coordinator.instrument_ctrl = _OkPort()

        self.assertIsNone(coordinator.resolve_measurement_run())
        self.assertTrue(
            any("尚未创建执行会话" in message for message in coordinator.errors)
        )

    def test_measurement_run_requires_a_connected_session(self):
        """旧运行与旧端口残留时，只有 ``CONNECTED`` 才允许交给测量页。"""
        coordinator = self._finalization_coordinator()
        coordinator.prepared_run = _prepared_run()
        coordinator.instrument_ctrl = _OkPort()
        coordinator._set_state(RunFlowState.DEVICE_SELECTION)

        self.assertIsNone(coordinator.resolve_measurement_run())
        self.assertTrue(
            any("不在已连接的测量会话" in message for message in coordinator.errors)
        )

        coordinator._set_state(RunFlowState.CONNECTED)

        self.assertIs(coordinator.resolve_measurement_run(), coordinator.prepared_run)

    def test_reconnect_reuses_the_committed_run_without_saving_or_freezing(self):
        coordinator = self._finalization_coordinator()
        previous_run = _prepared_run()
        coordinator.prepared_run = previous_run
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)
        coordinator._set_state(RunFlowState.RECONNECT_REQUIRED)

        with patch.object(
            coordinator._finalization._run_preparation, "prepare"
        ) as create:
            self.assertTrue(coordinator.finalize_configuration())

        create.assert_not_called()
        coordinator._configuration_editing.save_configuration.assert_not_called()
        self.assertIs(coordinator.instrument_worker.run, previous_run)
        self.assertIs(coordinator.state, RunFlowState.FINALIZING)

    def test_measurement_in_progress_blocks_finalization_before_any_action(self):
        controller = MagicMock()
        controller.state = SimpleNamespace(is_active=True)
        coordinator = self._finalization_coordinator(controller=controller)
        port = _OkPort()
        coordinator.instrument_ctrl = port
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)

        with patch.object(
            coordinator._finalization._run_preparation, "prepare"
        ) as create:
            self.assertFalse(coordinator.finalize_configuration())

        # 测量正在使用端口：不能保存、不能释放、不能冻结，也不能启动 worker。
        create.assert_not_called()
        coordinator._configuration_editing.save_configuration.assert_not_called()
        self.assertEqual(port.close_calls, 0)
        self.assertIs(coordinator.instrument_ctrl, port)
        self.assertIsNone(coordinator._pending_run)
        self.assertIsNone(coordinator.instrument_worker)
        self.assertTrue(
            any("测量正在运行" in message for message in coordinator.messages)
        )

    def test_measurement_in_progress_blocks_reconnect(self):
        controller = MagicMock()
        controller.state = SimpleNamespace(is_active=True)
        coordinator = self._finalization_coordinator(controller=controller)
        previous_run = _prepared_run()
        coordinator.prepared_run = previous_run
        coordinator._set_state(RunFlowState.RECONNECT_REQUIRED)

        self.assertFalse(coordinator.finalize_configuration())

        self.assertIs(coordinator.prepared_run, previous_run)
        self.assertIsNone(coordinator.instrument_worker)
        self.assertIs(coordinator.state, RunFlowState.RECONNECT_REQUIRED)

    def test_worker_cleanup_failure_blocks_the_next_transaction(self):
        coordinator = self._finalization_coordinator()
        coordinator.prepared_run = _prepared_run()
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)
        with patch.object(
            coordinator._finalization._run_preparation, "prepare",
            return_value=_prepared_run(),
        ):
            coordinator.prepare_pending_run()
        port = _FailingPort("RF 未确认关闭")
        # 连接 worker 在停止/异常路径自行关闭端口失败时保留的引用；线程已经退出，
        # 因此补偿可以立即进入端口收管。
        coordinator.instrument_worker = SimpleNamespace(
            unreleased_port=port, isRunning=lambda: False
        )

        coordinator.fail_finalization("仪器连接失败")

        self.assertTrue(coordinator.has_unreleased_ports())
        self.assertEqual(coordinator.unreleased_port_count(), 1)
        self.assertIsNone(coordinator.instrument_worker.unreleased_port)
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        with patch.object(
            coordinator._finalization._run_preparation, "prepare"
        ) as create:
            self.assertFalse(coordinator.finalize_configuration())
        create.assert_not_called()


class SessionAbandonTests(unittest.TestCase):
    """步骤 5：返回欢迎页前的显式会话放弃契约。

    放弃会话只解除本窗口的内存绑定：先确认可以导航（无测量/连接/最终化/未决清理），
    再释放端口，最后才清除当前与后台运行引用；运行目录与历史数据始终保留。
    """

    def _connected_coordinator(self, *, port=None, controller=None):
        page = _Page()
        coordinator = _coordinator(page=page, controller=controller or MagicMock())
        coordinator.prepared_run = _prepared_run()
        if port is not None:
            coordinator.instrument_ctrl = port
        coordinator._set_state(RunFlowState.CONNECTED)
        return coordinator, page

    def _assert_refused_with_warning(self, coordinator):
        self.assertTrue(
            any(title == "无法返回欢迎页" for title, _message in coordinator.warnings)
        )

    def test_abandon_without_a_port_clears_the_session_run_identity(self):
        coordinator, page = self._connected_coordinator()
        run = coordinator.prepared_run
        coordinator.background_run = run
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)

        with patch.object(
            coordinator._finalization._run_preparation, "prepare"
        ) as create:
            self.assertTrue(coordinator.abandon_current_session())

        # 放弃会话既不保存配置、也不创建新运行或撤销运行目录。
        create.assert_not_called()
        coordinator._configuration_editing.save_configuration.assert_not_called()
        self.assertIsNone(coordinator.prepared_run)
        self.assertIsNone(coordinator.background_run)
        self.assertIs(coordinator.state, RunFlowState.DEVICE_SELECTION)
        self.assertFalse(coordinator.has_unreleased_ports())
        # 状态可能本来就是 DEVICE_SELECTION：运行状态文案仍必须刷新。
        self.assertEqual(page.statuses[-1], "当前执行: 未连接")
        self.assertTrue(Path(run.run_directory).is_dir())

    def test_abandon_closes_the_port_before_forgetting_the_run(self):
        port = _OkPort()
        controller = MagicMock()
        coordinator, _page = self._connected_coordinator(
            port=port, controller=controller
        )
        run = coordinator.prepared_run

        self.assertTrue(coordinator.abandon_current_session())

        self.assertEqual(port.close_calls, 1)
        self.assertIsNone(coordinator.instrument_ctrl)
        # 关闭端口后 controller 不得再持有已失效的会话引用。
        controller.set_measurement_port.assert_called_once_with(None)
        self.assertIsNone(coordinator.prepared_run)
        self.assertIs(coordinator.state, RunFlowState.DEVICE_SELECTION)
        self.assertTrue(Path(run.run_directory).is_dir())

    def test_cleanup_failure_keeps_the_run_identity_and_the_unreleased_port(self):
        port = _FailingPort("RF 未确认关闭")
        coordinator, _page = self._connected_coordinator(port=port)
        run = coordinator.prepared_run

        self.assertFalse(coordinator.abandon_current_session())

        # 清理失败不得进入看似干净的新会话：运行身份、未决引用与人工清理状态都保留。
        self.assertIs(coordinator.prepared_run, run)
        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertTrue(coordinator.has_unreleased_ports())
        self.assertEqual(coordinator.unreleased_port_count(), 1)
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self._assert_refused_with_warning(coordinator)
        self.assertTrue(Path(run.run_directory).is_dir())

    def test_measurement_in_progress_refuses_abandon(self):
        controller = MagicMock()
        controller.state = SimpleNamespace(is_active=True)
        port = _OkPort()
        coordinator, _page = self._connected_coordinator(
            port=port, controller=controller
        )
        run = coordinator.prepared_run

        self.assertFalse(coordinator.abandon_current_session())

        self.assertIs(coordinator.prepared_run, run)
        self.assertIs(coordinator.instrument_ctrl, port)
        self.assertEqual(port.close_calls, 0)
        self.assertIs(coordinator.state, RunFlowState.CONNECTED)
        self._assert_refused_with_warning(coordinator)
        self.assertTrue(
            any("测量正在运行" in message for message in coordinator.messages)
        )

    def test_connection_worker_in_progress_refuses_abandon(self):
        port = _OkPort()
        coordinator, _page = self._connected_coordinator(port=port)
        run = coordinator.prepared_run
        worker = MagicMock()
        worker.isRunning.return_value = True
        coordinator.instrument_worker = worker

        self.assertFalse(coordinator.abandon_current_session())

        # 线程仍在使用资源：不丢弃 worker 引用，也不关闭它尚未交接的端口。
        self.assertIs(coordinator.prepared_run, run)
        self.assertIs(coordinator.instrument_ctrl, port)
        self.assertIs(coordinator.instrument_worker, worker)
        self.assertEqual(port.close_calls, 0)
        self.assertIs(coordinator.state, RunFlowState.CONNECTED)
        self._assert_refused_with_warning(coordinator)

    def test_finalization_in_progress_refuses_abandon(self):
        coordinator, _page = self._connected_coordinator()
        previous = coordinator.prepared_run
        pending = _prepared_run()
        coordinator._stage_pending_run(pending, created_here=True)
        coordinator._set_state(RunFlowState.FINALIZING)

        self.assertFalse(coordinator.abandon_current_session())

        self.assertIs(coordinator._pending_run, pending)
        self.assertIs(coordinator.prepared_run, previous)
        self.assertIs(coordinator.state, RunFlowState.FINALIZING)
        self._assert_refused_with_warning(coordinator)

    def test_existing_unreleased_ports_block_abandon(self):
        coordinator, _page = self._connected_coordinator()
        run = coordinator.prepared_run
        coordinator.instrument_ctrl = _FailingPort()
        self.assertFalse(coordinator.release_instrument_port())
        self.assertTrue(coordinator.has_unreleased_ports())

        self.assertFalse(coordinator.abandon_current_session())

        self.assertIs(coordinator.prepared_run, run)
        self.assertTrue(coordinator.has_unreleased_ports())
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self._assert_refused_with_warning(coordinator)

    def test_abandon_never_discards_or_deletes_the_saved_run(self):
        repository = _RunRepository()
        coordinator = _coordinator(page=_Page())
        run = _prepared_run(repository)
        coordinator.prepared_run = run
        coordinator.background_run = run
        coordinator._set_state(RunFlowState.CONNECTED)

        with patch(
            "presentation.qt.run_finalization.discard_unstarted_run"
        ) as discard:
            self.assertTrue(coordinator.abandon_current_session())

        # 放弃会话不是补偿：绝不撤销运行，磁盘上的运行目录仍属于历史记录。
        discard.assert_not_called()
        self.assertEqual(repository.discarded, [])
        self.assertTrue(Path(run.run_directory).is_dir())

    def test_abandoned_run_can_no_longer_start_a_measurement(self):
        page = _Page(driver_mode=True)
        coordinator = _coordinator(page=page)
        coordinator.prepared_run = _prepared_run()
        coordinator.instrument_ctrl = _OkPort()
        coordinator._set_state(RunFlowState.CONNECTED)

        self.assertTrue(coordinator.abandon_current_session())

        self.assertIsNone(coordinator.resolve_measurement_run())
        self.assertTrue(
            any("尚未创建执行会话" in message for message in coordinator.errors)
        )
        # 新会话的模式只能来自页面选择，不再来自已放弃的旧运行。
        self.assertTrue(coordinator.amplifier_driver_mode())


class ConfigurationSnapshotCoordinatorTests(unittest.TestCase):
    """配置保存/加载与执行上下文分离：保存不建运行目录，连接时才冻结会话。"""

    def _saveable_config(self):
        return {
            "schema_version": "1.2",
            "test_frequencies": [2.4],
            "signal_source": {
                "power_scan_plans": [
                    {"start_power": -10.0, "step": 1.0, "stop_power": 0.0}
                ]
            },
            "compression_point": {"type": "5dB"},
            "driver_mode": {"enabled": False},
            "attenuator": {"type": "30dB"},
            "dut_config": {"max_input_power": 30.0},
        }

    def _snapshot_coordinator(self, *, controller=None):
        coordinator = _coordinator(page=_Page(), controller=controller)
        coordinator.config = self._saveable_config()
        coordinator.configuration_snapshots = MagicMock()
        return coordinator

    def test_save_configuration_does_not_create_an_execution_context(self):
        coordinator = self._snapshot_coordinator()

        with patch.object(
            coordinator._finalization._run_preparation, "prepare"
        ) as create:
            self.assertTrue(coordinator.save_configuration())

        create.assert_not_called()
        self.assertIsNone(coordinator.background_run)
        self.assertIsNone(coordinator.prepared_run)
        coordinator.gui_data_service.configuration.save.assert_called_once_with(
            coordinator.config
        )

    def test_save_named_configuration_writes_a_snapshot_without_a_context(self):
        coordinator = self._snapshot_coordinator()
        snapshot = SimpleNamespace(
            display_name="功放测试",
            configuration_path=Path(
                "configurations/功放测试_20261114_0905/功放测试.json"
            ),
        )
        coordinator.configuration_snapshots.save.return_value = snapshot

        with patch.object(
            coordinator._finalization._run_preparation, "prepare"
        ) as create:
            saved = coordinator.save_named_configuration("功放测试")

        create.assert_not_called()
        self.assertTrue(saved.configuration_saved)
        self.assertIs(saved.snapshot, snapshot)
        self.assertIs(coordinator.last_configuration_snapshot, snapshot)
        self.assertIsNone(coordinator.background_run)
        coordinator.configuration_snapshots.save.assert_called_once_with(
            "功放测试", coordinator.config
        )

    def test_save_named_configuration_forwards_the_rack_layout_metadata(self):
        coordinator = self._snapshot_coordinator()

        coordinator.save_named_configuration(
            "功放测试", rack_slots={"DP8B1519": 4}
        )

        coordinator.configuration_snapshots.save.assert_called_once_with(
            "功放测试", coordinator.config, rack_slots={"DP8B1519": 4}
        )

    def test_save_named_configuration_rejects_an_invalid_name_before_writing(self):
        coordinator = self._snapshot_coordinator()

        outcome = coordinator.save_named_configuration("../逃逸")

        self.assertFalse(outcome.configuration_saved)
        self.assertIsNone(outcome.snapshot)
        coordinator.gui_data_service.configuration.save.assert_not_called()
        coordinator.configuration_snapshots.save.assert_not_called()
        self.assertIsNotNone(coordinator.last_save_error)

    def test_named_snapshot_includes_power_drafts_without_requiring_runnability(self):
        """保存是可编辑草稿：电源页的未保存修改要落盘，但不要求计划已可运行。"""
        coordinator = self._snapshot_coordinator()
        coordinator.power_page = SimpleNamespace(
            validate=lambda: False,
            build_config=lambda base=None: {
                **(base or {}),
                "power_draft_marker": True,
            },
        )

        outcome = coordinator.save_named_configuration("功放测试")

        self.assertTrue(outcome.configuration_saved)
        self.assertIsNotNone(outcome.snapshot)
        self.assertTrue(coordinator.config["power_draft_marker"])
        coordinator.configuration_snapshots.save.assert_called_once_with(
            "功放测试", coordinator.config
        )

    def test_snapshot_failure_reports_that_the_current_configuration_was_saved(self):
        coordinator = self._snapshot_coordinator()
        coordinator.configuration_snapshots.save.side_effect = OSError("磁盘已满")

        outcome = coordinator.save_named_configuration("功放测试")

        self.assertTrue(outcome.configuration_saved)
        self.assertIsNone(outcome.snapshot)
        self.assertIn("当前工作配置已保存", str(outcome.error))
        self.assertIsNone(coordinator.last_configuration_snapshot)
        self.assertIn("当前工作配置已保存", str(coordinator.last_save_error))

    def test_connecting_the_same_configuration_reuses_the_committed_context(self):
        coordinator = self._snapshot_coordinator()
        old = _prepared_run()
        old.hardware_config = copy.deepcopy(self._saveable_config())
        coordinator.prepared_run = old
        coordinator.background_run = old
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)
        coordinator.release_instrument_for_new_run = MagicMock(return_value=True)

        with patch.object(
            coordinator._finalization._run_preparation, "prepare"
        ) as create:
            pending = coordinator.prepare_pending_run()

        create.assert_not_called()
        self.assertIs(pending, old)
        self.assertIs(coordinator._pending_run, old)
        self.assertFalse(coordinator._pending_run_created_here)

    def test_unusable_frozen_snapshot_is_not_reused(self):
        coordinator = self._snapshot_coordinator()
        old = _prepared_run()
        old.hardware_config = copy.deepcopy(self._saveable_config())
        old.hardware_connection_path = MagicMock(
            side_effect=ValueError("硬件配置快照已被删除")
        )
        coordinator.prepared_run = old
        coordinator.background_run = old
        coordinator._configuration_editing.save_configuration = MagicMock(return_value=True)
        coordinator.release_instrument_for_new_run = MagicMock(return_value=True)
        newer = _prepared_run()

        with patch.object(
            coordinator._finalization._run_preparation, "prepare",
            return_value=newer,
        ) as create:
            pending = coordinator.prepare_pending_run()

        create.assert_called_once()
        self.assertIs(pending, newer)
        self.assertTrue(coordinator._pending_run_created_here)

    def test_load_named_configuration_backfills_the_draft_without_a_context(self):
        coordinator = self._snapshot_coordinator()
        document = self._saveable_config()
        document["note"] = "现场配置"
        coordinator.configuration_snapshots.load.return_value = document

        with patch.object(
            coordinator._finalization._run_preparation, "prepare"
        ) as create:
            self.assertTrue(
                coordinator.load_named_configuration(
                    "configurations/功放测试/功放测试.json"
                )
            )

        create.assert_not_called()
        self.assertEqual(coordinator.config["note"], "现场配置")
        self.assertIsNone(coordinator.background_run)
        self.assertIsNone(coordinator.last_load_error)

    def test_load_named_configuration_keeps_the_draft_on_failure(self):
        coordinator = self._snapshot_coordinator()
        coordinator.configuration_snapshots.load.side_effect = ValueError("坏文件")

        self.assertFalse(
            coordinator.load_named_configuration("configurations/x/x.json")
        )

        self.assertEqual(coordinator.config, self._saveable_config())
        self.assertIsNotNone(coordinator.last_load_error)
        self.assertTrue(
            any("加载配置失败" in message for message in coordinator.messages)
        )

    def test_changed_config_blocks_reconnecting_the_previous_session(self):
        coordinator = self._snapshot_coordinator()
        old = _prepared_run()
        old.hardware_config = copy.deepcopy(self._saveable_config())
        coordinator.prepared_run = old
        coordinator.background_run = old
        coordinator._set_state(RunFlowState.RECONNECT_REQUIRED)

        self.assertTrue(coordinator.can_reconnect_current_run())

        coordinator.config["test_frequencies"] = [2.5]
        self.assertTrue(coordinator.save_configuration())

        self.assertFalse(coordinator.can_reconnect_current_run())

    def test_reconnect_commit_does_not_replace_a_newer_background_context(self):
        coordinator = _coordinator(page=_Page())
        old = _prepared_run()
        newer = _prepared_run()
        coordinator.prepared_run = old
        coordinator.background_run = newer
        coordinator._reconnecting = True
        coordinator._set_state(RunFlowState.FINALIZING)

        self.assertTrue(coordinator.commit_finalization(_OkPort()))

        self.assertIs(coordinator.prepared_run, old)
        self.assertIs(coordinator.background_run, newer)

    def test_loaded_run_snapshot_stays_isolated_from_the_editing_draft(self):
        """加载运行后的界面编辑不得就地改写冻结快照，否则复用判断会被污染。"""
        coordinator = _coordinator(page=_Page())
        frozen = {
            "test_frequencies": [2.4],
            "instruments": {"power_supplies": {"s1": {"label": "旧电源"}}},
        }
        prepared = SimpleNamespace(
            run_id=RUN_ID,
            run_directory=Path("runs") / RUN_ID,
            hardware_config=frozen,
        )

        self.assertTrue(coordinator.apply_run_configuration(prepared))

        coordinator.config["test_frequencies"].append(2.6)
        coordinator.config["instruments"]["power_supplies"]["s1"]["label"] = "新电源"

        self.assertEqual(frozen["test_frequencies"], [2.4])
        self.assertEqual(
            frozen["instruments"]["power_supplies"]["s1"]["label"], "旧电源"
        )


class ConfigurationPagePortTests(unittest.TestCase):

    def test_bind_rejects_a_page_without_the_required_capabilities(self):
        coordinator = _coordinator()

        with self.assertRaises(TypeError) as raised:
            coordinator.bind_test_config_page(SimpleNamespace(validate=lambda: True))

        message = str(raised.exception)
        for name in ("build_config", "apply_config", "set_run_status", "driver_mode_requested"):
            self.assertIn(name, message)

    def test_real_test_config_page_satisfies_the_port(self):
        import os

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import QObject
        from PySide6.QtWidgets import QApplication

        from presentation.qt.quick.test_edit_session import TestEditSession

        self.assertIsNotNone(QApplication.instance() or QApplication([]))

        class _Wizard(QObject):
            page = "test"

            def write_block_reason(self):
                return ""

            def run_edit_block_reason(self):
                return ""

        page = TestEditSession(_Wizard(), None)
        self.assertIsInstance(page, TestConfigurationPagePort)

    def test_building_configuration_requires_a_bound_page(self):
        coordinator = _coordinator()

        with self.assertRaisesRegex(RuntimeError, "配置页"):
            coordinator.build_configuration_from_ui()

    def test_building_configuration_uses_the_coordinator_config_as_base(self):
        page = _Page()
        coordinator = _coordinator(page=page)
        coordinator.config = {"test_frequencies": [2.4]}

        built = coordinator.build_configuration_from_ui()

        self.assertEqual(built, {"test_frequencies": [2.4]})
        self.assertIs(page.bases[-1], coordinator.config)

    def test_building_configuration_merges_the_power_fragment_after_the_parameter_page(self):
        page = _Page()
        power = _Page()

        def build_power_fragment(base=None):
            power.bases.append(base)
            return {**dict(base or {}), "power_fragment": True}

        power.build_config = build_power_fragment
        coordinator = _coordinator(page=page)
        coordinator.bind_power_page(power)
        coordinator.config = {"test_frequencies": [2.4]}

        built = coordinator.build_configuration_from_ui()

        self.assertEqual(
            built, {"test_frequencies": [2.4], "power_fragment": True}
        )
        self.assertIs(page.bases[-1], coordinator.config)
        self.assertEqual(power.bases[-1], {"test_frequencies": [2.4]})

    def test_validate_configuration_requires_both_pages(self):
        page = _Page(valid=True)
        power = _Page(valid=False)
        coordinator = _coordinator(page=page)
        coordinator.bind_power_page(power)
        coordinator._configuration_editing.update_configuration_from_ui = MagicMock()

        self.assertFalse(coordinator.validate_configuration())
        coordinator._configuration_editing.update_configuration_from_ui.assert_called_once_with()

    def test_run_configuration_backfill_rolls_back_both_pages_on_failure(self):
        page = _Page()
        power = _Page(apply_error=ConfigBackfillError("电源页回填失败"))
        coordinator = _coordinator(page=page)
        coordinator.bind_power_page(power)
        prepared = SimpleNamespace(hardware_config={"test_frequencies": [1.0]})

        self.assertFalse(coordinator.apply_run_configuration(prepared))

        # 测试配置页先回填了新配置，随后电源页失败：测试配置页必须回到调用前的读数。
        self.assertEqual(
            page.applied, [{"test_frequencies": [1.0]}, {}]
        )
        self.assertEqual(coordinator.config, {})

    def test_driver_mode_uses_the_page_port_not_widgets(self):
        page = _Page(driver_mode=True)
        coordinator = _coordinator(page=page)

        self.assertTrue(coordinator.amplifier_driver_mode())

    def test_frozen_run_wins_over_the_page_for_driver_mode(self):
        page = _Page(driver_mode=True)
        coordinator = _coordinator(page=page)
        coordinator.prepared_run = SimpleNamespace(
            configuration=SimpleNamespace(test_plan=SimpleNamespace(driver_enabled=False))
        )

        self.assertFalse(coordinator.amplifier_driver_mode())

    def test_bind_reports_the_initial_run_status_to_the_page(self):
        page = _Page()
        _coordinator(page=page)

        self.assertEqual(page.statuses, ["当前执行: 未连接"])


class ConfigurationLoadTests(unittest.TestCase):
    """加载已保存配置：单一读取入口；失败时告警并清空，不留旧配置。"""

    def test_load_configuration_reads_through_the_gui_data_service(self):
        service = MagicMock()
        document = {"schema_version": "1.2", "test_frequencies": [2.4]}
        service.configuration.load.return_value = document
        coordinator = _coordinator(service=service)

        loaded = coordinator.load_configuration()

        self.assertEqual(
            loaded, {"schema_version": "1.2", "test_frequencies": [2.4]}
        )
        self.assertIs(loaded, coordinator.config)
        # 协调器持有自己的顶层副本：后续组装/保存不得改写服务返回的对象。
        self.assertIsNot(loaded, document)
        self.assertEqual(coordinator.warnings, [])
        self.assertFalse(coordinator.seeded_configuration_from_template)
        service.configuration.load.assert_called_once_with()

    def test_missing_configuration_is_seeded_from_the_injected_template(self):
        service = MagicMock()
        service.configuration.load.side_effect = FileNotFoundError("config.json")
        template = {"schema_version": "1.2", "test_frequencies": [1.0]}
        coordinator = _coordinator(
            service=service,
            configuration_template=lambda: template,
        )

        loaded = coordinator.load_configuration()

        self.assertEqual(loaded, template)
        self.assertIs(loaded, coordinator.config)
        self.assertIsNot(loaded, template)
        self.assertTrue(coordinator.seeded_configuration_from_template)
        self.assertEqual(coordinator.warnings, [])
        # 生成当前配置仍走配置端口的唯一保存入口；协调器不自己写文件。
        service.configuration.save.assert_called_once_with(template)

    def test_template_failure_warns_and_starts_without_configuration(self):
        service = MagicMock()
        service.configuration.load.side_effect = FileNotFoundError("config.json")

        def broken_template():
            raise ValueError("模板损坏")

        coordinator = _coordinator(
            service=service,
            configuration_template=broken_template,
        )

        loaded = coordinator.load_configuration()

        self.assertEqual(loaded, {})
        self.assertFalse(coordinator.seeded_configuration_from_template)
        service.configuration.save.assert_not_called()
        self.assertEqual(
            coordinator.warnings,
            [("配置加载", "当前配置不存在，且未能从默认模板生成: 模板损坏")],
        )

    def test_missing_configuration_without_a_template_warns(self):
        service = MagicMock()
        service.configuration.load.side_effect = FileNotFoundError("config.json")
        coordinator = _coordinator(service=service)

        loaded = coordinator.load_configuration()

        self.assertEqual(loaded, {})
        self.assertFalse(coordinator.seeded_configuration_from_template)
        service.configuration.save.assert_not_called()
        self.assertEqual(
            coordinator.warnings,
            [("配置加载", "当前配置不存在，且未装配默认配置模板")],
        )

    def test_load_failure_warns_and_clears_the_previous_configuration(self):
        service = MagicMock()
        service.configuration.load.side_effect = OSError("文件损坏")
        coordinator = _coordinator(service=service)
        coordinator.config = {"stale": True}

        loaded = coordinator.load_configuration()

        self.assertEqual(loaded, {})
        self.assertEqual(coordinator.config, {})
        self.assertEqual(
            coordinator.warnings, [("配置加载", "无法加载配置文件: 文件损坏")]
        )


class RootConfigurationRebuildCoordinatorTests(unittest.TestCase):
    """S1.4：协调器注入模板校验回调并转发 1.0 根配置的显式重建。"""

    @staticmethod
    def _legacy():
        return {"schema_version": "1.0", "test_frequencies": [1.0]}

    @staticmethod
    def _valid_template():
        from tests.support.gui_contract_doubles import fully_valid_gui_config

        return fully_valid_gui_config()

    def test_retired_root_load_is_read_only_and_does_not_save(self):
        service = MagicMock()
        legacy = self._legacy()
        service.configuration.load.return_value = legacy
        loader = MagicMock(return_value=self._valid_template())
        coordinator = _coordinator(service=service, configuration_template=loader)
        page = _Page()
        coordinator.bind_test_config_page(page)

        loaded = coordinator.load_configuration()

        self.assertEqual(loaded, legacy)
        self.assertEqual(coordinator.config, legacy)
        service.configuration.save.assert_not_called()
        loader.assert_not_called()
        self.assertTrue(coordinator.configuration_rebuild_required())
        self.assertIsNotNone(coordinator.editing_read_only_reason())
        self.assertEqual(coordinator.configuration_draft_origin, "disk")
        self.assertEqual(
            coordinator.last_version_classification.status.value, "retired"
        )
        self.assertIsNotNone(page.read_only_reasons[-1])

    def test_rebuild_configuration_from_template_forwards_success(self):
        service = MagicMock()
        legacy = self._legacy()
        service.configuration.load.return_value = legacy
        template = self._valid_template()
        loader = MagicMock(return_value=template)
        coordinator = _coordinator(service=service, configuration_template=loader)
        page = _Page()
        coordinator.bind_test_config_page(page)
        coordinator.load_configuration()

        self.assertTrue(coordinator.rebuild_configuration_from_template())

        loader.assert_called_once_with()
        service.configuration.save.assert_called_once()
        written = service.configuration.save.call_args[0][0]
        self.assertEqual(written, template)
        self.assertIsNot(written, template)
        self.assertEqual(coordinator.config, template)
        self.assertEqual(coordinator.configuration_draft_origin, "disk")
        self.assertEqual(
            coordinator.last_version_classification.status.value, "current"
        )
        self.assertIsNone(coordinator.editing_read_only_reason())
        self.assertFalse(coordinator.configuration_rebuild_required())
        self.assertIsNone(page.read_only_reasons[-1])

    def test_rebuild_rejects_template_missing_formal_sections_without_saving(self):
        service = MagicMock()
        legacy = self._legacy()
        service.configuration.load.return_value = legacy
        loader = MagicMock(return_value={"schema_version": "1.2"})
        coordinator = _coordinator(service=service, configuration_template=loader)
        coordinator.load_configuration()

        self.assertFalse(coordinator.rebuild_configuration_from_template())

        service.configuration.save.assert_not_called()
        self.assertEqual(coordinator.warnings[-1][0], "配置重建")
        self.assertIn("test_plan", coordinator.warnings[-1][1])
        self.assertIn("run_mapping", coordinator.warnings[-1][1])
        self.assertEqual(coordinator.config, legacy)
        self.assertTrue(coordinator.configuration_rebuild_required())
        self.assertIsNotNone(coordinator.editing_read_only_reason())

    def test_rebuild_rejects_non_current_template_without_saving(self):
        service = MagicMock()
        legacy = self._legacy()
        service.configuration.load.return_value = legacy
        loader = MagicMock(
            return_value={
                "schema_version": "1.1",
                "test_plan": {},
                "run_mapping": {},
            }
        )
        coordinator = _coordinator(service=service, configuration_template=loader)
        coordinator.load_configuration()

        self.assertFalse(coordinator.rebuild_configuration_from_template())

        service.configuration.save.assert_not_called()
        self.assertEqual(coordinator.warnings[-1][0], "配置重建")
        self.assertEqual(coordinator.config, legacy)
        self.assertTrue(coordinator.configuration_rebuild_required())

    def test_rebuild_save_failure_keeps_retired_state_and_reports_warning(self):
        service = MagicMock()
        legacy = self._legacy()
        service.configuration.load.return_value = legacy
        service.configuration.save.side_effect = OSError("写回失败")
        template = self._valid_template()
        loader = MagicMock(return_value=template)
        coordinator = _coordinator(service=service, configuration_template=loader)
        coordinator.load_configuration()

        self.assertFalse(coordinator.rebuild_configuration_from_template())

        service.configuration.save.assert_called_once()
        self.assertEqual(coordinator.warnings[-1][0], "配置重建")
        self.assertIn("写回失败", coordinator.warnings[-1][1])
        self.assertEqual(coordinator.config, legacy)
        self.assertTrue(coordinator.configuration_rebuild_required())
        self.assertIsNotNone(coordinator.editing_read_only_reason())

    def test_rebuild_write_succeeded_but_backfill_failed_reports_written_fact(self):
        service = MagicMock()
        legacy = self._legacy()
        service.configuration.load.return_value = legacy
        template = self._valid_template()
        loader = MagicMock(return_value=template)
        coordinator = _coordinator(service=service, configuration_template=loader)
        page = _Page(apply_error=ConfigBackfillError("页面拒绝回填"))
        coordinator.bind_test_config_page(page)
        coordinator.load_configuration()

        self.assertFalse(coordinator.rebuild_configuration_from_template())

        service.configuration.save.assert_called_once()
        self.assertEqual(coordinator.warnings[-1][0], "配置重建")
        self.assertIn("页面回填失败", coordinator.warnings[-1][1])
        self.assertIn("重新打开配置", coordinator.warnings[-1][1])
        self.assertIsNotNone(coordinator.last_save_error)
        self.assertIn("页面回填失败", str(coordinator.last_save_error))
        self.assertEqual(coordinator.config, legacy)
        self.assertTrue(coordinator.configuration_rebuild_required())
        self.assertIsNotNone(coordinator.editing_read_only_reason())


class FeedbackCallbackTests(unittest.TestCase):
    def test_feedback_callbacks_are_required(self):
        for missing in ("log", "warn", "error"):
            with self.subTest(missing=missing):
                kwargs = {
                    "log": lambda _message: None,
                    "warn": lambda _title, _message: None,
                    "error": lambda _message: None,
                    "gui_data_service": MagicMock(),
                    "controller": MagicMock(),
                    **coordinator_factory_kwargs(),
                }
                kwargs.pop(missing)
                with self.assertRaises(TypeError):
                    ApplicationCoordinator(**kwargs)

    def test_non_callable_feedback_is_rejected(self):
        with self.assertRaises(TypeError):
            ApplicationCoordinator(
                log=None,
                warn=lambda _title, _message: None,
                error=lambda _message: None,
                gui_data_service=MagicMock(),
                controller=MagicMock(),
                **coordinator_factory_kwargs(),
            )


class ArchivalLocationTests(unittest.TestCase):
    """归档位置只服务“打开结果目录/报告”：必须属于当前运行且在运行目录内。"""

    def _coordinator(self, run_directory="D:/runs/current"):
        coordinator = _coordinator()
        coordinator.prepared_run = SimpleNamespace(
            run_id=RUN_ID,
            run_directory=Path(run_directory) if run_directory else None,
        )
        return coordinator

    def test_current_run_directory_is_returned(self):
        coordinator = self._coordinator()

        self.assertEqual(
            coordinator.archival_location(RUN_ID), str(Path("D:/runs/current"))
        )

    def test_artifact_path_is_resolved_inside_the_run_directory(self):
        coordinator = self._coordinator()

        location = coordinator.archival_location(
            RUN_ID, "artifacts/amplifier_report.html"
        )

        self.assertEqual(
            location,
            str(Path("D:/runs/current") / "artifacts" / "amplifier_report.html"),
        )

    def test_other_runs_are_refused(self):
        coordinator = self._coordinator()

        self.assertIsNone(coordinator.archival_location("20261027T101500Z_0ther0id"))
        self.assertTrue(
            any("当前运行不是它" in message for message in coordinator.messages)
        )

    def test_artifact_paths_outside_artifacts_are_refused(self):
        coordinator = self._coordinator()

        self.assertIsNone(
            coordinator.archival_location(RUN_ID, "results/amplifier_measurement.json")
        )
        self.assertTrue(
            any("路径不合法" in message for message in coordinator.messages)
        )

    def test_without_a_current_run_nothing_is_located(self):
        coordinator = _coordinator()

        self.assertIsNone(coordinator.archival_location(RUN_ID))
        self.assertTrue(
            any("当前运行不是它" in message for message in coordinator.messages)
        )

    def test_current_run_id_is_a_silent_query(self):
        coordinator = self._coordinator()

        self.assertEqual(coordinator.current_run_id(), RUN_ID)
        self.assertEqual(coordinator.errors, [])

        coordinator.prepared_run = None
        self.assertIsNone(coordinator.current_run_id())
        self.assertEqual(coordinator.errors, [])
        self.assertEqual(coordinator.messages, [])


class StageReuseTests(unittest.TestCase):
    """阶段四：成功阶段保留端口复用，异常/结算失败必须关闭并标记需重连。"""

    def _coordinator_for(self, status, port):
        controller = MagicMock()
        controller.state.kind = MeasurementKind.AMPLIFIER
        controller.state.status = status
        coordinator = _coordinator(controller=controller)
        coordinator.instrument_ctrl = port
        coordinator.prepared_run = SimpleNamespace(run_id=RUN_ID)
        coordinator._set_state(RunFlowState.CONNECTED)
        return coordinator

    def test_completed_stage_keeps_the_port_for_reuse(self):
        port = _SettlingPort()
        coordinator = self._coordinator_for(MeasurementStatus.COMPLETED, port)

        self.assertTrue(coordinator.release_port_after_measurement())

        self.assertIs(coordinator.instrument_ctrl, port)
        self.assertEqual(port.end_stage_calls, 1)
        self.assertEqual(port.close_calls, 0)
        self.assertIs(coordinator.state, RunFlowState.CONNECTED)
        self.assertFalse(coordinator.has_unreleased_ports())

    def test_completed_stage_without_a_settle_entry_is_closed(self):
        port = _OkPort()
        coordinator = self._coordinator_for(MeasurementStatus.COMPLETED, port)

        self.assertTrue(coordinator.release_port_after_measurement())

        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertEqual(port.close_calls, 1)
        self.assertIs(coordinator.state, RunFlowState.RECONNECT_REQUIRED)
        self.assertTrue(
            any("没有阶段结算入口" in message for message in coordinator.messages)
        )

    def test_settle_failure_closes_the_port_and_requires_reconnect(self):
        port = _SettlingPort(settle_error=RuntimeError("RF 未确认关闭"))
        coordinator = self._coordinator_for(MeasurementStatus.COMPLETED, port)

        self.assertTrue(coordinator.release_port_after_measurement())

        self.assertEqual(port.end_stage_calls, 1)
        self.assertEqual(port.close_calls, 1)
        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertIs(coordinator.state, RunFlowState.RECONNECT_REQUIRED)
        self.assertTrue(
            any("阶段结束安全清理失败" in message for message in coordinator.messages)
        )

    def test_settle_and_close_failure_requires_manual_cleanup(self):
        port = _SettlingPort(
            settle_error=RuntimeError("RF 未确认关闭"),
            close_errors=[RuntimeError("电源仍在输出")],
        )
        coordinator = self._coordinator_for(MeasurementStatus.COMPLETED, port)

        self.assertFalse(coordinator.release_port_after_measurement())

        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertTrue(coordinator.has_unreleased_ports())
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)

    def test_cancelled_failed_or_emergency_stopped_stage_closes_the_port(self):
        for status in (
            MeasurementStatus.FAILED,
            MeasurementStatus.CANCELLED,
            MeasurementStatus.EMERGENCY_STOPPED,
        ):
            with self.subTest(status=status):
                port = _SettlingPort()
                coordinator = self._coordinator_for(status, port)

                self.assertTrue(coordinator.release_port_after_measurement())

                self.assertEqual(port.end_stage_calls, 0)
                self.assertEqual(port.close_calls, 1)
                self.assertIsNone(coordinator.instrument_ctrl)
                self.assertIs(coordinator.state, RunFlowState.RECONNECT_REQUIRED)

    def test_closed_stage_detaches_the_port_from_the_controller(self):
        """关闭端口后 controller 不能再把已关闭的会话交给下一阶段。"""
        port = _SettlingPort()
        coordinator = self._coordinator_for(MeasurementStatus.FAILED, port)
        coordinator.controller.set_measurement_port.reset_mock()

        self.assertTrue(coordinator.release_port_after_measurement())

        coordinator.controller.set_measurement_port.assert_called_once_with(None)

    def test_reused_stage_keeps_the_controller_port_reference(self):
        port = _SettlingPort()
        coordinator = self._coordinator_for(MeasurementStatus.COMPLETED, port)
        coordinator.controller.set_measurement_port.reset_mock()

        self.assertTrue(coordinator.release_port_after_measurement())

        coordinator.controller.set_measurement_port.assert_not_called()

    def test_an_active_measurement_does_not_block_port_release(self):
        """运行中的测量无法替换引用；释放端口本身仍然必须完成。"""
        port = _SettlingPort()
        coordinator = self._coordinator_for(MeasurementStatus.FAILED, port)
        coordinator.controller.set_measurement_port.side_effect = RuntimeError(
            "测量运行期间不能替换测量端口"
        )

        self.assertTrue(coordinator.release_port_after_measurement())

        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertEqual(port.close_calls, 1)

    def test_non_measurement_state_leaves_the_port_alone(self):
        controller = MagicMock()
        controller.state.kind = None
        coordinator = _coordinator(controller=controller)
        port = _SettlingPort()
        coordinator.instrument_ctrl = port

        self.assertTrue(coordinator.release_port_after_measurement())

        self.assertIs(coordinator.instrument_ctrl, port)
        self.assertEqual(port.end_stage_calls, 0)
        self.assertEqual(port.close_calls, 0)


class StageStartFailureTests(unittest.TestCase):
    """阶段在 worker 创建前失败：没有线程结束事件，端口仍必须由协调器关闭。"""

    def test_begin_stage_failure_closes_the_port_and_requires_reconnect(self):
        from presentation.qt.measurement_controller import MeasurementController
        from presentation.qt.measurement_controller_contract import MeasurementCommand
        from presentation.qt.measurement_state import MeasurementKind

        from tests.contract_doubles import contract_run

        class _NotReusablePort:
            def __init__(self):
                self.close_calls = 0

            def begin_stage(self):
                raise RuntimeError("RF 输出尚未关闭")

            def close_all(self, *, close_rf=False):
                self.close_calls += 1
                return []

        port = _NotReusablePort()
        controller = MeasurementController(
            {MeasurementKind.AMPLIFIER: MagicMock()},
            lambda: "config.json",
            measurement_port=port,
        )
        coordinator = _coordinator(controller=controller)
        coordinator.instrument_ctrl = port
        coordinator.prepared_run = SimpleNamespace(run_id=RUN_ID)
        coordinator._set_state(RunFlowState.CONNECTED)

        self.assertFalse(
            controller.start_amplifier(
                MeasurementCommand("config.json", contract_run())
            )
        )

        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertEqual(port.close_calls, 1)
        self.assertIs(coordinator.state, RunFlowState.RECONNECT_REQUIRED)
        self.assertTrue(any("阶段启动失败" in message for message in coordinator.messages))


class MockModeTests(unittest.TestCase):
    """Mock 配置：只读身份、真机入口隔离与普通配置恢复。"""

    def _saveable_config(self):
        return {
            "schema_version": "1.2",
            "test_frequencies": [2.4],
            "signal_source": {
                "power_scan_plans": [
                    {"start_power": -10.0, "step": 1.0, "stop_power": 0.0}
                ]
            },
            "compression_point": {"type": "5dB"},
            "driver_mode": {"enabled": False},
            "attenuator": {"type": "30dB"},
            "dut_config": {"max_input_power": 30.0},
        }

    def _mock_paths(self):
        class _Paths:
            def require_scenario_path_for(self, measurement_type):
                return Path(f"{measurement_type}.scenario.json")

        return _Paths()

    def _mock_coordinator(self, *, page=None):
        coordinator = _coordinator(
            page=page or _Page(),
            controller=MagicMock(),
            configuration_snapshots=MagicMock(),
            mock_paths=self._mock_paths(),
        )
        coordinator.update_configuration_from_ui = MagicMock()
        coordinator.save_configuration = MagicMock(return_value=True)
        coordinator.configuration_snapshots.load.return_value = (
            self._saveable_config()
        )
        return coordinator

    def _load_mock(self, coordinator, display_name="Mock"):
        self.assertTrue(
            coordinator.load_named_configuration(
                "configurations/Mock/Mock.json", display_name=display_name
            )
        )

    def test_loading_a_mock_snapshot_marks_mock_mode_without_a_run(self):
        page = _Page()
        coordinator = self._mock_coordinator(page=page)

        self._load_mock(coordinator, display_name="  mock  ")

        self.assertEqual(coordinator.mock_configuration_name(), "mock")
        self.assertTrue(coordinator.is_mock_mode())
        self.assertFalse(coordinator.is_simulated_run_active())
        self.assertIsNone(coordinator.prepared_run)
        self.assertEqual(page.simulation_modes[-1][0], True)
        self.assertIn("Mock 仿真配置", page.simulation_modes[-1][1])
        # 版本只读与 Mock 只读分开：Mock 不占用 version 只读原因。
        self.assertIsNone(coordinator.editing_read_only_reason())
        self.assertIn("Mock", coordinator.run_status_text())

    def test_loading_a_normal_snapshot_clears_mock_mode(self):
        page = _Page()
        coordinator = self._mock_coordinator(page=page)
        self._load_mock(coordinator)

        self._load_mock(coordinator, display_name="普通配置")

        self.assertIsNone(coordinator.mock_configuration_name())
        self.assertFalse(coordinator.is_mock_mode())
        self.assertFalse(page.simulation_modes[-1][0])

    def test_mock_mode_refuses_the_real_instrument_entry(self):
        coordinator = self._mock_coordinator()
        self._load_mock(coordinator)
        coordinator._instrument_worker_factory = MagicMock()

        self.assertFalse(coordinator.connect_instruments())

        coordinator._instrument_worker_factory.assert_not_called()
        self.assertTrue(
            any("不会连接真实仪器" in message for _title, message in coordinator.warnings)
        )

    def test_mock_mode_refuses_named_configuration_saves(self):
        coordinator = self._mock_coordinator()
        self._load_mock(coordinator)

        outcome = coordinator.save_named_configuration("Mock 副本")

        self.assertFalse(outcome.configuration_saved)
        self.assertIsNone(outcome.snapshot)
        self.assertIsNotNone(outcome.error)
        coordinator.configuration_snapshots.save.assert_not_called()

    def test_mock_mode_refuses_direct_configuration_saves(self):
        coordinator = self._mock_coordinator()
        self._load_mock(coordinator)

        saved = ApplicationCoordinator.save_configuration(coordinator)

        self.assertFalse(saved)
        self.assertIsNotNone(coordinator.last_save_error)
        coordinator.gui_data_service.configuration.save.assert_not_called()

    def test_loading_mock_while_a_formal_session_is_active_is_refused(self):
        coordinator = self._mock_coordinator()
        coordinator.prepared_run = SimpleNamespace(run_id=RUN_ID)
        coordinator._set_state(RunFlowState.CONNECTED)
        original = dict(coordinator.config)
        page = coordinator.test_config_page
        applied_before = len(page.applied)

        loaded = coordinator.load_named_configuration(
            "configurations/Mock/Mock.json", display_name="Mock"
        )

        self.assertFalse(loaded)
        self.assertIsNotNone(coordinator.last_load_error)
        self.assertIsNone(coordinator.mock_configuration_name())
        self.assertEqual(coordinator.config, original)
        self.assertEqual(len(page.applied), applied_before)
        coordinator.configuration_snapshots.load.assert_not_called()

    def test_stale_connected_state_does_not_open_a_mock_session(self):
        coordinator = self._mock_coordinator()
        self._load_mock(coordinator)
        coordinator._set_state(RunFlowState.CONNECTED)

        self.assertFalse(coordinator.measurement_session_ready())

    def test_abandoning_the_session_clears_mock_state_and_page_lock(self):
        page = _Page()
        coordinator = self._mock_coordinator(page=page)
        self._load_mock(coordinator)

        self.assertTrue(coordinator.abandon_current_session())

        self.assertIsNone(coordinator.mock_configuration_name())
        self.assertFalse(coordinator.is_mock_mode())
        self.assertIs(coordinator.state, RunFlowState.DEVICE_SELECTION)
        self.assertFalse(page.simulation_modes[-1][0])
        self.assertEqual(coordinator.run_status_text(), "当前执行: 未连接")


class ConfigurationMigrationObserverTests(unittest.TestCase):
    """S3.6：协调器迁移状态门面、观察者生命周期与异常隔离。"""

    def _preview(self, document, *, source_kind, **_kwargs):
        return ConfigurationMigrationPreview(
            source_kind=ConfigurationMigrationSourceKind(source_kind),
            source_version="1.1",
            target_version="1.2",
            outcome=ConfigurationMigrationOutcome.UPGRADE_AVAILABLE,
            changes=(),
            preserved_fields=(),
            confirmation_items=(),
            completion_items=(),
            issues=(),
            source_fingerprint="fingerprint",
            candidate_document={"schema_version": "1.2"},
        )

    def _service(self):
        service = MagicMock()
        service.configuration.load.return_value = {
            "schema_version": "1.1",
            "test_frequencies": [2.4],
        }
        return service

    def test_observer_callbacks_follow_pending_and_single_failure_is_isolated(self):
        coordinator = _coordinator(
            service=self._service(),
            configuration_migration_preview=self._preview,
        )
        failing = MagicMock(side_effect=RuntimeError("观察者不可用"))
        healthy = MagicMock()
        unregister_failing = coordinator.add_migration_state_observer(failing)
        unregister_healthy = coordinator.add_migration_state_observer(healthy)
        self.assertTrue(callable(unregister_failing))
        self.assertTrue(callable(unregister_healthy))

        coordinator.load_configuration()

        self.assertTrue(coordinator.migration_pending)
        self.assertIsNotNone(coordinator.migration_preview)
        failing.assert_called_once_with()
        healthy.assert_called_once_with()
        self.assertTrue(any(title == "配置升级" for title, _message in coordinator.warnings))

        coordinator.cancel_configuration_migration()
        self.assertFalse(coordinator.migration_pending)
        self.assertIsNone(coordinator.migration_preview)
        self.assertEqual(failing.call_count, 2)
        self.assertEqual(healthy.call_count, 2)

        healthy.reset_mock()
        unregister_healthy()
        unregister_healthy()
        self.assertTrue(coordinator.request_configuration_migration_preview())
        failing.assert_called()
        healthy.assert_not_called()
        unregister_failing()
        self.assertTrue(coordinator.cancel_configuration_migration())
        self.assertEqual(healthy.call_count, 0)

    def test_save_gate_failure_keeps_old_run_and_port_and_reopens_preview(self):
        service = self._service()
        service.configuration.save.return_value = None
        coordinator = _coordinator(
            page=_Page(),
            service=service,
            configuration_migration_preview=self._preview,
        )
        coordinator.load_configuration()
        self.assertTrue(coordinator.migration_pending)
        self.assertTrue(coordinator.cancel_configuration_migration())
        self.assertFalse(coordinator.migration_pending)

        previous_run = _prepared_run()
        previous_background = _prepared_run()
        port = _OkPort()
        coordinator.prepared_run = previous_run
        coordinator.background_run = previous_background
        coordinator.instrument_ctrl = port
        author = MagicMock(side_effect=AssertionError("1.1 不得静默 author"))

        with patch.object(
            coordinator._configuration_editing,
            "_configuration_author",
            author,
        ), patch.object(
            coordinator._finalization._run_preparation, "prepare"
        ) as create:
            self.assertFalse(coordinator.finalize_configuration())

        create.assert_not_called()
        author.assert_not_called()
        service.configuration.save.assert_not_called()
        self.assertIs(coordinator.prepared_run, previous_run)
        self.assertIs(coordinator.background_run, previous_background)
        self.assertIs(coordinator.instrument_ctrl, port)
        self.assertEqual(port.close_calls, 0)
        self.assertIsNone(coordinator._pending_run)
        self.assertTrue(coordinator.migration_pending)
        self.assertIsNotNone(coordinator.migration_preview)
        self.assertIn("升级", str(coordinator.last_save_error))
        self.assertIn("预览", str(coordinator.last_save_error))
        self.assertIn("确认", str(coordinator.last_save_error))
        self.assertTrue(
            any(
                "版本门禁" in message and "升级预览" in message
                for _title, message in coordinator.warnings
            )
        )
        self.assertTrue(
            any(
                "版本门禁" in message and "升级预览" in message
                for message in coordinator.messages
            )
        )

    def test_freeze_version_gate_after_release_requires_reconnect_and_reopens_preview(self):
        service = self._service()
        coordinator = _coordinator(
            page=_Page(),
            service=service,
            configuration_migration_preview=self._preview,
        )
        coordinator.load_configuration()
        self.assertTrue(coordinator.cancel_configuration_migration())
        self.assertFalse(coordinator.migration_pending)

        previous_run = _prepared_run()
        previous_background = _prepared_run()
        port = _OkPort()
        coordinator.prepared_run = previous_run
        coordinator.background_run = previous_background
        coordinator.instrument_ctrl = port
        coordinator._configuration_editing.save_configuration = MagicMock(
            return_value=True
        )
        version_gate_error = ValueError(
            "旧版配置不能创建执行上下文: 旧版配置不能创建或继续运行，"
            "请在配置页核对功率语义并重新保存为 1.2（保存会显式升级配置）；"
            "当前为 '1.1'"
        )

        with patch.object(
            coordinator._finalization._run_preparation,
            "prepare",
            side_effect=version_gate_error,
        ) as create:
            self.assertFalse(coordinator.finalize_configuration())

        create.assert_called_once()
        self.assertEqual(port.close_calls, 1)
        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertIs(coordinator.prepared_run, previous_run)
        self.assertIs(coordinator.background_run, previous_background)
        self.assertIsNone(coordinator._pending_run)
        self.assertIs(coordinator.state, RunFlowState.RECONNECT_REQUIRED)
        self.assertTrue(coordinator.migration_pending)
        self.assertIsNotNone(coordinator.migration_preview)
        self.assertTrue(
            any(
                "版本门禁" in message and "升级预览" in message
                for message in coordinator.messages
            )
        )
        self.assertTrue(
            any(
                "重新保存" in message and "版本门禁" in message
                for message in coordinator.messages
            )
        )
        self.assertTrue(
            any(
                "重新保存" in message and "版本门禁" in message
                for _title, message in coordinator.warnings
            )
        )

    def test_on_configuration_persisted_does_not_author_1_1_and_keeps_pending(self):
        import presentation.qt.run_finalization as run_finalization_module

        service = self._service()
        coordinator = _coordinator(
            service=service,
            configuration_migration_preview=self._preview,
        )
        coordinator.load_configuration()
        self.assertTrue(coordinator.cancel_configuration_migration())
        frozen_1_2 = coordinator._author_configuration_document(
            {"schema_version": "1.1", "test_frequencies": [2.4]}
        )
        previous_run = _prepared_run()
        previous_run.hardware_config = frozen_1_2
        coordinator.prepared_run = previous_run

        with patch.object(
            run_finalization_module.ConfigurationAuthoringService,
            "author_document",
            wraps=run_finalization_module.ConfigurationAuthoringService.author_document,
        ) as author:
            coordinator._finalization.on_configuration_persisted()

        self.assertTrue(coordinator._saved_configuration_pending)
        self.assertEqual(author.call_count, 1)
        authored_document = author.call_args.args[0]
        self.assertEqual(authored_document.values["schema_version"], "1.2")

    def test_direct_construction_without_migration_dependencies_keeps_existing_behavior(self):
        coordinator = _coordinator(service=self._service())

        loaded = coordinator.load_configuration()

        self.assertEqual(loaded["schema_version"], "1.1")
        self.assertFalse(coordinator.migration_pending)
        self.assertIsNone(coordinator.migration_preview)
        self.assertFalse(coordinator.request_configuration_migration_preview())
        with self.assertRaises(TypeError):
            coordinator.add_migration_state_observer(object())


if __name__ == "__main__":
    unittest.main()
