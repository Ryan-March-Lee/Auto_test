"""PG-04 D10：仪器资源会话的 worker 收管顺序与返回值契约。"""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call

from presentation.qt.instrument_port_lifecycle import InstrumentPortManager
from presentation.qt.instrument_session import InstrumentSession
from presentation.qt.run_flow_state import RunFlowState
from presentation.qt.run_session_state import RunSessionState


def _session(*, workers, controller=None):
    return InstrumentSession(
        ports=InstrumentPortManager(log=Mock()),
        workers=workers,
        session=RunSessionState(),
        controller=controller or SimpleNamespace(current_worker=None),
        log=Mock(),
        warn=Mock(),
        state_provider=lambda: RunFlowState.CONFIGURING,
        set_state=Mock(),
        measurement_is_active=Mock(return_value=False),
        refuse_while_measuring=Mock(return_value=False),
        run_status_text=Mock(return_value="status"),
        run_status_changed=Mock(),
        abandon_pending_run=Mock(return_value=True),
        abort_finalization=Mock(return_value=True),
        notify_recovery_settled=Mock(),
        notify_finalization_settled=Mock(),
    )


class InstrumentSessionWorkerAdoptionTests(unittest.TestCase):
    def test_adopts_connection_recovery_and_measurement_workers_in_order(self):
        connection = object()
        recovery = object()
        measurement = object()
        workers = Mock()
        workers.connection_worker = connection
        workers.recovery_worker = recovery
        workers.adopt_worker_port.side_effect = [True, False, False]
        session = _session(
            workers=workers,
            controller=SimpleNamespace(current_worker=measurement),
        )

        self.assertTrue(session.adopt_worker_unreleased_port())

        self.assertEqual(
            workers.adopt_worker_port.call_args_list,
            [call(connection), call(recovery), call(measurement)],
        )

    def test_checks_every_worker_and_returns_false_when_none_was_adopted(self):
        workers = Mock()
        workers.connection_worker = object()
        workers.recovery_worker = object()
        workers.adopt_worker_port.return_value = False
        session = _session(workers=workers)

        self.assertFalse(session.adopt_worker_unreleased_port())

        self.assertEqual(workers.adopt_worker_port.call_count, 3)


if __name__ == "__main__":
    unittest.main()
