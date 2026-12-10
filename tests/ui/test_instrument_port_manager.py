"""PG-04 D6：仪器端口所有权、未决清理与阶段复用契约。"""

import unittest
from pathlib import Path
from unittest.mock import MagicMock

from presentation.qt.application_coordinator import ApplicationCoordinator
from presentation.qt.instrument_port_lifecycle import InstrumentPortManager
from presentation.qt.run_flow_state import RunFlowState
from tests.support.runtime_factories import coordinator_factory_kwargs


class _Port:
    def __init__(self, *, close_errors=(), settle_errors=None, has_settle=True):
        self.close_errors = list(close_errors)
        self.settle_errors = settle_errors
        self.has_settle = has_settle
        if not has_settle:
            self.end_stage = None
        self.close_calls = []
        self.settle_calls = 0
        self.retry_calls = 0
        self.fail_retry = False

    def close_all(self, *, close_rf=False):
        self.close_calls.append(close_rf)
        return list(self.close_errors)

    def end_stage(self):
        self.settle_calls += 1
        if self.settle_errors:
            raise self.settle_errors[0]

    def retry_held_power_shutdown(self):
        self.retry_calls += 1
        if self.fail_retry:
            raise RuntimeError("供电保持联锁未解除")


class InstrumentPortManagerTests(unittest.TestCase):
    def test_install_and_take_transfer_the_single_current_reference(self):
        manager = InstrumentPortManager(log=lambda _message: None)
        first = _Port()
        second = _Port()

        self.assertFalse(manager.install_port(None))
        self.assertTrue(manager.install_port(first))
        self.assertFalse(manager.install_port(second))
        self.assertIs(manager.current_port, first)
        self.assertIs(manager.take_current_port(), first)
        self.assertIsNone(manager.current_port)
        self.assertTrue(manager.install_port(second))

    def test_close_failure_is_deduplicated_by_identity_and_success_forgets_it(self):
        manager = InstrumentPortManager(log=lambda _message: None)
        port = _Port(close_errors=(RuntimeError("RF 未确认关闭"),))

        self.assertFalse(manager.close_port(port))
        manager.remember_unreleased_port(port)
        self.assertFalse(manager.close_port(port))

        self.assertEqual(manager.unreleased_port_count(), 1)
        self.assertIs(manager.unreleased_ports[0], port)
        port.close_errors.clear()
        self.assertTrue(manager.close_port(port))
        self.assertFalse(manager.has_unreleased_ports())

    def test_close_failure_records_the_supplied_run_identity(self):
        manager = InstrumentPortManager(log=lambda _message: None)
        run = object()
        port = _Port(close_errors=(RuntimeError("RF unknown"),))
        self.assertFalse(manager.close_port(port, run=run))
        self.assertIs(manager.port_run(port), run)

    def test_unreleased_snapshot_cannot_mutate_manager_ownership(self):
        manager = InstrumentPortManager(log=lambda _message: None)
        port = _Port(close_errors=(RuntimeError("失败"),))
        manager.remember_unreleased_port(port)

        snapshot = manager.unreleased_ports

        self.assertIsInstance(snapshot, tuple)
        self.assertEqual(snapshot, (port,))
        self.assertEqual(manager.unreleased_port_count(), 1)

    def test_retry_runs_held_power_recovery_before_close_and_keeps_failures(self):
        manager = InstrumentPortManager(log=lambda _message: None)
        port = _Port(close_errors=(RuntimeError("RF 未确认关闭"),))
        manager.remember_unreleased_port(port)
        port.fail_retry = True

        self.assertFalse(manager.retry_unreleased_ports())
        self.assertEqual(port.retry_calls, 1)
        self.assertEqual(port.close_calls, [])
        self.assertEqual(manager.unreleased_port_count(), 1)

        port.fail_retry = False
        port.close_errors.clear()
        self.assertTrue(manager.retry_unreleased_ports())
        self.assertEqual(port.retry_calls, 2)
        self.assertEqual(port.close_calls, [True])
        self.assertFalse(manager.has_unreleased_ports())

    def test_successful_stage_settlement_reuses_the_same_port(self):
        manager = InstrumentPortManager(log=lambda _message: None)
        port = _Port()
        manager.install_port(port)

        self.assertTrue(manager.settle_current_port())

        self.assertEqual(port.settle_calls, 1)
        self.assertEqual(port.close_calls, [])
        self.assertIs(manager.current_port, port)

    def test_missing_stage_settlement_requires_close_without_losing_reference(self):
        manager = InstrumentPortManager(log=lambda _message: None)
        port = _Port(has_settle=False)
        manager.install_port(port)

        self.assertIsNone(manager.settle_current_port())

        self.assertIs(manager.current_port, port)
        self.assertEqual(port.close_calls, [])

    def test_failed_stage_settlement_requires_close_without_losing_reference(self):
        manager = InstrumentPortManager(log=lambda _message: None)
        failure = RuntimeError("RF 未确认关闭")
        port = _Port(settle_errors=(failure,))
        manager.install_port(port)

        self.assertIsNone(manager.settle_current_port())

        self.assertIs(manager.current_port, port)
        self.assertEqual(port.close_calls, [])

    def test_recovery_clears_only_the_verified_run_even_when_old_close_is_unconfirmed(self):
        messages = []
        manager = InstrumentPortManager(log=messages.append)
        run = object()
        port = _Port(close_errors=(RuntimeError("旧 transport 已断开"),))
        other = _Port()
        manager.remember_unreleased_port(port, run=run)
        manager.remember_unreleased_port(other, run=object())

        self.assertFalse(manager.release_stale_ports_after_recovery(run))

        self.assertEqual(port.close_calls, [True])
        self.assertEqual(other.close_calls, [])
        self.assertEqual(manager.unreleased_ports, (other,))
        self.assertTrue(any("恢复后释放旧仪器会话未确认" in message for message in messages))

    def test_conflicting_run_sources_are_treated_as_unknown(self):
        messages = []
        manager = InstrumentPortManager(log=messages.append)
        run, other = object(), object()
        port = _Port()
        manager.remember_unreleased_port(port, run=run)
        manager.remember_unreleased_port(port, run=other)

        self.assertEqual(manager.recovery_run_candidate(), (None, False))
        self.assertIsNone(manager.port_run(port))
        self.assertTrue(any("来源不明" in message for message in messages))

        # 清理成功后冲突标记随引用一起移除，同一对象可在下一次连接重新登记。
        manager.close_port(port)
        manager.remember_unreleased_port(port, run=other)
        self.assertEqual(manager.recovery_run_candidate(), (other, True))

    def test_recovery_refuses_unknown_or_mixed_port_sources(self):
        manager = InstrumentPortManager(log=lambda _message: None)
        run = object()
        known = _Port()
        unknown = _Port()
        manager.remember_unreleased_port(known, run=run)
        manager.remember_unreleased_port(unknown)
        candidate, unambiguous = manager.recovery_run_candidate()
        self.assertIsNone(candidate)
        self.assertFalse(unambiguous)
        self.assertFalse(manager.release_stale_ports_after_recovery(run))
        self.assertEqual(manager.unreleased_ports, (unknown,))

    def test_taken_port_keeps_its_run_identity_until_close_result(self):
        manager = InstrumentPortManager(log=lambda _message: None)
        run = object()
        port = _Port(close_errors=(RuntimeError("RF unknown"),))
        manager.install_port(port, run=run)
        self.assertIs(manager.take_current_port(), port)
        self.assertFalse(manager.close_port(port))
        self.assertIs(manager.port_run(port), run)

    def test_replacement_deduplicates_legacy_unreleased_assignment(self):
        manager = InstrumentPortManager(log=lambda _message: None)
        port = _Port()

        manager.replace_unreleased_ports((port, port))

        self.assertEqual(manager.unreleased_port_count(), 1)

    def test_log_callback_is_required(self):
        with self.assertRaises(TypeError):
            InstrumentPortManager(log=None)


class InstrumentPortCoordinatorCompatibilityTests(unittest.TestCase):
    def _coordinator(self):
        controller = MagicMock()
        controller.is_busy = False
        controller.state.is_active = False
        coordinator = ApplicationCoordinator(
            controller=controller,
            gui_data_service=MagicMock(),
            config_path=Path("config.json"),
            log=lambda _message: None,
            warn=lambda _title, _message: None,
            error=lambda _message: None,
            **coordinator_factory_kwargs(),
        )
        return coordinator

    def test_coordinator_properties_forward_to_the_single_manager(self):
        coordinator = self._coordinator()
        port = _Port(close_errors=(RuntimeError("RF 未确认关闭"),))

        coordinator.instrument_ctrl = port
        coordinator._unreleased_ports = [port, port]

        self.assertIs(coordinator._instrument_ports.current_port, port)
        self.assertEqual(coordinator._instrument_ports.unreleased_port_count(), 1)
        self.assertIs(coordinator._unreleased_ports[0], port)

    def test_release_failure_detaches_before_close_and_preserves_retry_reference(self):
        coordinator = self._coordinator()
        port = _Port(close_errors=(RuntimeError("RF 未确认关闭"),))
        coordinator.instrument_ctrl = port
        coordinator._set_state(RunFlowState.CONNECTED)

        self.assertFalse(coordinator.release_instrument_port())

        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertEqual(coordinator.controller.set_measurement_port.call_args_list[-1].args, (None,))
        self.assertEqual(port.close_calls, [True])
        self.assertIs(coordinator._unreleased_ports[0], port)
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)


if __name__ == "__main__":
    unittest.main()
