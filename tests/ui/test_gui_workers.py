import threading
import time
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication

from presentation.qt.workers import (
    AmplifierWorker,
    CableLossWorker,
    DriverMappingWorker,
    InstrumentWorker,
)


class _CableService:
    def __init__(self, path1_done):
        self.path1_done = path1_done
        self.last_result = {"cable_losses": {"2.4": {"cable1": 1.0}}}
        self.continue_called = threading.Event()
        self.stop_called = threading.Event()
        self.finish_thread = None

    def finish_pending_stop(self):
        self.finish_thread = threading.get_ident()
        raise RuntimeError("unexpected direct finish")

    def set_step_pause_callback(self, callback):
        self.step_pause_callback = callback

    def measure_all_frequencies(self):
        self.path1_done.set()

    def continue_to_step2(self):
        self.continue_called.set()

    def stop_measurement(self):
        self.stop_called.set()


class _ControlledPauseCableService:
    """在 measure_all_frequencies 内发布路径 2 提示并可控阻塞，确定性地覆盖确认时序。"""

    def __init__(self):
        self.last_result = {"cable_losses": {"2.4": {"cable1": 1.0}}}
        self.step_pause_callback = None
        self.measure_entered = threading.Event()
        self.allow_pause = threading.Event()
        self.pause_published = threading.Event()
        self.allow_return = threading.Event()
        self.continue_called = threading.Event()
        self.continue_calls = 0
        self.finish_calls = 0

    def set_step_pause_callback(self, callback):
        self.step_pause_callback = callback

    def measure_all_frequencies(self):
        self.measure_entered.set()
        if not self.allow_pause.wait(2):
            raise RuntimeError("测试未释放路径 2 提示边界")
        self.step_pause_callback("请连接路径2")
        self.pause_published.set()
        if not self.allow_return.wait(2):
            raise RuntimeError("测试未释放路径 1 返回边界")

    def continue_to_step2(self):
        self.continue_calls += 1
        self.continue_called.set()

    def finish_pending_stop(self):
        self.finish_calls += 1
        raise RuntimeError("unexpected direct finish")


class _DriverMappingService:
    def __init__(self):
        self.last_result = {
            "raw_points": {
                "2.4": [
                    {
                        "source_power_dbm": -10.0,
                        "driver_output_power_dbm": 1.0,
                        "gain_db": 11.0,
                    }
                ]
            }
        }
        self.stop_called = threading.Event()
        self.measure_called = threading.Event()

    def stop_measurement(self):
        self.stop_called.set()

    def measure_all_frequencies(self):
        self.measure_called.set()


class _AmplifierService:
    def __init__(self):
        self.last_result = {"results": {"2.4": {"compression_point": 1.0}}}
        self.stop_called = threading.Event()
        self.measure_called = threading.Event()

    def stop_measurement(self):
        self.stop_called.set()

    def measure_all_frequencies(self):
        self.measure_called.set()


class _CancellableService:
    """消费共享令牌，模拟用例在安全边界清理并传播取消。"""

    def __init__(self):
        self.last_result = None
        self.last_partial_result = None
        self.token = None
        self.measure_calls = 0
        self.cleanup_calls = 0
        self.cleanup_thread = None

    def set_step_pause_callback(self, _callback):
        pass

    def measure_all_frequencies(self):
        self.measure_calls += 1
        try:
            self.token.raise_if_cancelled()
            raise AssertionError("cancelled service must not start a measurement scan")
        finally:
            self.cleanup_calls += 1
            self.cleanup_thread = threading.get_ident()

    def finish_pending_stop(self):
        self.cleanup_calls += 1
        self.cleanup_thread = threading.get_ident()
        self.token.raise_if_cancelled()


class _StopDuringValidation:
    """在 worker 校验运行契约时触发停止请求的替身运行契约。

    worker 必须在校验通过后、创建测量用例前再次检查停止意图：唯一判据
    :func:`application.run_service.has_run_contract` 先读 ``run_id``（读取顺序是判据
    实现的一部分，见该函数 docstring），这里让该读取触发 ``worker.stop()``，从而精确
    覆盖该分支，证明停止后不再装配测量对象（也就不会有任何硬件动作）。
    """

    def __init__(self, worker):
        self._worker = worker

    @property
    def run_id(self):
        self._worker.stop()
        return "run-worker"

    run_repository = object()
    run_directory = "runs/run-worker"

    def hardware_connection_path(self):
        return None


class GuiWorkerTests(unittest.TestCase):
    @staticmethod
    def _contract_run():
        return type("PreparedRun", (), {
            "run_repository": object(),
            "run_id": "run-worker",
            "run_directory": "runs/run-worker",
            "hardware_connection_path": lambda self: None,
        })()
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QCoreApplication.instance() or QCoreApplication([])

    def test_cable_loss_second_step_runs_in_worker_thread(self):
        path1_done = threading.Event()
        service = _CableService(path1_done)
        prepared = self._contract_run()
        worker = CableLossWorker(
            prepared_run=prepared,
            sleep_fn=lambda _: None,
            measurement_factory=Mock(return_value=service),
        )
        worker.start()
        self.assertTrue(path1_done.wait(1))
        deadline = time.monotonic() + 1
        while not worker._waiting_for_continue and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(worker.isRunning())
        worker.continue_stage2_measurement()
        self.assertTrue(service.continue_called.wait(1))
        worker.wait(1000)

        self.assertIs(worker.measurement_factory.call_args.kwargs["prepared_run"], prepared)
        self.assertTrue(service.continue_called.is_set())
        self.assertFalse(worker.isRunning())

    def test_cable_loss_prompt_is_published_after_worker_can_accept_confirmation(self):
        service = _ControlledPauseCableService()
        worker = CableLossWorker(
            prepared_run=self._contract_run(),
            sleep_fn=lambda _: None,
            measurement_factory=Mock(return_value=service),
        )
        results = []
        errors = []
        stopped = []
        worker.signals.result.connect(results.append)
        worker.signals.error.connect(errors.append)
        worker.signals.stopped.connect(stopped.append)
        worker.start()
        try:
            self.assertTrue(service.measure_entered.wait(1))
            service.allow_pause.set()
            self.assertTrue(service.pause_published.wait(1))
            # 路径 2 提示已从 worker 发出，但 measure_all_frequencies 尚未返回：
            # worker 必须先进入可确认状态，页面立即到达的确认才不会丢失。
            self.assertTrue(worker._waiting_for_continue)
            worker.continue_stage2_measurement()
            worker.continue_stage2_measurement()
            self.assertTrue(worker._continue_requested)
            service.allow_return.set()
            self.assertTrue(service.continue_called.wait(1))
            self.assertTrue(worker.wait(2000))
        finally:
            service.allow_pause.set()
            service.allow_return.set()
            worker.stop()
            worker.wait(2000)
            QCoreApplication.processEvents()

        self.assertEqual(service.continue_calls, 1)
        self.assertEqual(service.finish_calls, 0)
        self.assertEqual(errors, [])
        self.assertEqual(stopped, [])
        self.assertEqual(len(results), 1)
        self.assertFalse(worker.isRunning())

    def test_cable_loss_stale_confirmation_is_ignored_and_path2_is_not_auto_confirmed(self):
        service = _ControlledPauseCableService()
        worker = CableLossWorker(
            prepared_run=self._contract_run(),
            sleep_fn=lambda _: None,
            measurement_factory=Mock(return_value=service),
        )
        errors = []
        stopped = []
        worker.signals.error.connect(errors.append)
        worker.signals.stopped.connect(stopped.append)
        worker.start()
        try:
            self.assertTrue(service.measure_entered.wait(1))
            # 路径 2 提示发布前的确认（旧/早信号）不得预置继续意图。
            worker.continue_stage2_measurement()
            self.assertFalse(worker._continue_requested)
            self.assertEqual(service.continue_calls, 0)

            service.allow_pause.set()
            self.assertTrue(service.pause_published.wait(1))
            service.allow_return.set()
            self.assertTrue(worker._waiting_for_continue)
            self.assertFalse(service.continue_called.wait(0.05))
            self.assertTrue(worker.isRunning())

            worker.continue_stage2_measurement()
            self.assertTrue(service.continue_called.wait(1))
            self.assertTrue(worker.wait(2000))
        finally:
            service.allow_pause.set()
            service.allow_return.set()
            worker.stop()
            worker.wait(2000)
            QCoreApplication.processEvents()

        self.assertEqual(service.continue_calls, 1)
        self.assertEqual(service.finish_calls, 0)
        self.assertEqual(errors, [])
        self.assertEqual(stopped, [])
        self.assertFalse(worker.isRunning())

    def test_cable_loss_stop_at_prompt_rejects_late_confirmation_without_path2(self):
        service = _ControlledPauseCableService()
        worker = CableLossWorker(
            prepared_run=self._contract_run(),
            sleep_fn=lambda _: None,
            measurement_factory=Mock(return_value=service),
        )
        results = []
        errors = []
        stopped = []
        worker.signals.result.connect(results.append)
        worker.signals.error.connect(errors.append)
        worker.signals.stopped.connect(stopped.append)
        worker.start()
        try:
            self.assertTrue(service.measure_entered.wait(1))
            service.allow_pause.set()
            self.assertTrue(service.pause_published.wait(1))
            self.assertTrue(worker._waiting_for_continue)

            worker.stop()
            worker.continue_stage2_measurement()
            service.allow_return.set()
            self.assertTrue(worker.wait(2000))
        finally:
            service.allow_pause.set()
            service.allow_return.set()
            worker.stop()
            worker.wait(2000)
            QCoreApplication.processEvents()

        self.assertEqual(service.continue_calls, 0)
        self.assertEqual(service.finish_calls, 1)
        self.assertEqual(results, [])
        self.assertEqual(errors, [])
        self.assertEqual(stopped, ["用户停止"])
        self.assertFalse(worker.isRunning())

    def test_stopping_at_cable_loss_checkpoint_releases_worker(self):
        path1_done = threading.Event()
        service = _CableService(path1_done)
        prepared = self._contract_run()
        worker = CableLossWorker(
            prepared_run=prepared,
            sleep_fn=lambda _: None,
            measurement_factory=Mock(return_value=service),
        )

        stopped = []
        worker.signals.stopped.connect(stopped.append)
        worker.start()
        self.assertTrue(path1_done.wait(1))
        worker.stop()
        worker.wait(1000)
        QCoreApplication.processEvents()

        self.assertFalse(service.stop_called.is_set())
        self.assertFalse(worker.isRunning())
        self.assertIsNotNone(service.finish_thread)
        self.assertNotEqual(service.finish_thread, threading.get_ident())
        self.assertEqual(stopped, ["用户停止"])

    def test_missing_prepared_run_prevents_measurement_service_creation(self):
        worker = CableLossWorker(prepared_run=None, sleep_fn=lambda _: None, measurement_factory=Mock())
        errors = []
        worker.signals.error.connect(errors.append)

        factory = worker.measurement_factory
        worker.run()

        factory.assert_not_called()
        self.assertIsNone(worker.service)
        self.assertEqual(
            errors,
            ["应用用例构造失败: 线损测量必须携带有效执行会话契约（PreparedRun）；请先完成配置并点击“连接仪器”"],
        )

    def test_workers_do_not_implicitly_prepare_a_legacy_run(self):
        for worker_type, factory_name in (
            (DriverMappingWorker, "create_driver_mapping_measurement"),
            (AmplifierWorker, "create_amplifier_measurement"),
        ):
            with self.subTest(worker=worker_type.__name__):
                errors = []
                worker = worker_type(prepared_run=None, measurement_factory=Mock())
                worker.signals.error.connect(errors.append)
                factory = worker.measurement_factory
                worker.run()
                factory.assert_not_called()
                self.assertEqual(len(errors), 1)
                self.assertIn("必须携带有效执行会话契约（PreparedRun）", errors[0])

    def test_workers_reject_non_contract_run_objects(self):
        """传入的不是运行契约对象时同样在创建测量前失败。"""
        for worker_type, factory_name, label in (
            (CableLossWorker, "create_cable_loss_measurement", "线损"),
            (DriverMappingWorker, "create_driver_mapping_measurement", "驱动映射"),
            (AmplifierWorker, "create_amplifier_measurement", "主功放"),
        ):
            with self.subTest(worker=worker_type.__name__):
                errors = []
                worker = worker_type(prepared_run=object(), sleep_fn=lambda _: None, measurement_factory=Mock())
                worker.signals.error.connect(errors.append)
                factory = worker.measurement_factory
                worker.run()
                factory.assert_not_called()
                self.assertIsNone(worker.service)
                self.assertEqual(
                    errors,
                    [f"应用用例构造失败: {label}测量必须携带有效执行会话契约（PreparedRun）；请先完成配置并点击“连接仪器”"],
                )

    def test_cable_loss_stop_during_run_contract_validation_skips_measurement(self):
        """运行契约校验期间收到停止请求时，不得继续创建测量服务（无硬件动作）。"""
        worker = CableLossWorker(prepared_run=None, sleep_fn=lambda _: None, measurement_factory=Mock())
        stopped = []
        worker.signals.stopped.connect(stopped.append)
        worker.prepared_run = _StopDuringValidation(worker)

        factory = worker.measurement_factory
        worker.run()

        factory.assert_not_called()
        self.assertEqual(stopped, ["用户停止"])
        self.assertIsNone(worker.service)

    def test_cable_loss_stop_after_assembly_enters_cancellation_path(self):
        service = _CancellableService()
        stopped = []
        worker = CableLossWorker(
            prepared_run=self._contract_run(),
            sleep_fn=lambda _: None,
            measurement_factory=Mock(),
        )
        worker.signals.stopped.connect(stopped.append)

        def create_and_stop(*_args, **kwargs):
            service.token = kwargs["cancellation_token"]
            worker.stop()
            return service

        worker.measurement_factory = create_and_stop
        worker.run()

        self.assertEqual(service.measure_calls, 1)
        self.assertEqual(service.cleanup_calls, 1)
        self.assertEqual(stopped, ["用户停止"])
        self.assertIsNone(worker.measurement_port)

    def test_measurement_factory_is_explicitly_injected(self):
        prepared = self._contract_run()
        service = _DriverMappingService()
        calls = []

        def factory(*args, **kwargs):
            calls.append((args, kwargs))
            return service

        worker = DriverMappingWorker(
            prepared_run=prepared,
            sleep_fn=lambda _: None,
            measurement_factory=factory,
        )
        worker.run()

        self.assertIs(worker.service, service)
        self.assertTrue(service.measure_called.is_set())
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], ())
        self.assertIs(calls[0][1]["prepared_run"], prepared)

    def test_driver_mapping_worker_forwards_the_selected_cable_loss_path(self):
        calls = []
        service = _DriverMappingService()
        worker = DriverMappingWorker(
            prepared_run=self._contract_run(),
            cable_loss_path="test_results/cable_loss/20260101T000000Z_abcd.json",
            cable_loss_digest="digest-cable",
            sleep_fn=lambda _: None,
            measurement_factory=lambda *_args, **kwargs: calls.append(kwargs)
            or service,
        )
        worker.run()

        self.assertEqual(
            calls[0]["cable_loss_path"],
            "test_results/cable_loss/20260101T000000Z_abcd.json",
        )
        self.assertEqual(calls[0]["cable_loss_digest"], "digest-cable")
        self.assertNotIn("driver_mapping_path", calls[0])

    def test_amplifier_worker_forwards_both_selected_paths(self):
        calls = []
        service = _AmplifierService()
        worker = AmplifierWorker(
            prepared_run=self._contract_run(),
            cable_loss_path="test_results/cable_loss/20260101T000000Z_abcd.json",
            driver_mapping_path=(
                "test_results/driver_mapping/20260102T000000Z_ef01.json"
            ),
            cable_loss_digest="digest-cable",
            driver_mapping_digest="digest-mapping",
            sleep_fn=lambda _: None,
            measurement_factory=lambda *_args, **kwargs: calls.append(kwargs)
            or service,
        )
        worker.run()

        self.assertEqual(
            calls[0]["cable_loss_path"],
            "test_results/cable_loss/20260101T000000Z_abcd.json",
        )
        self.assertEqual(
            calls[0]["driver_mapping_path"],
            "test_results/driver_mapping/20260102T000000Z_ef01.json",
        )
        self.assertEqual(calls[0]["cable_loss_digest"], "digest-cable")
        self.assertEqual(calls[0]["driver_mapping_digest"], "digest-mapping")

    def test_measurement_workers_publish_structured_results(self):
        cases = (
            (DriverMappingWorker, _DriverMappingService, "driver_mapping"),
            (AmplifierWorker, _AmplifierService, "amplifier"),
        )
        for worker_type, service_type, _label in cases:
            with self.subTest(worker=worker_type.__name__):
                results = []
                worker = worker_type(
                    prepared_run=self._contract_run(),
                    sleep_fn=lambda _: None,
                    measurement_factory=lambda *_args, **_kwargs: service_type(),
                )
                worker.signals.result.connect(results.append)
                worker.run()
                self.assertEqual(len(results), 1)
                self.assertIsInstance(results[0], dict)

    def test_measurement_construction_failure_uses_application_error_signal(self):
        errors = []
        worker = AmplifierWorker(
            prepared_run=self._contract_run(),
            measurement_factory=lambda *_args, **_kwargs: (_ for _ in ()).throw(
                RuntimeError("request assembly failed")
            ),
        )
        worker.signals.error.connect(errors.append)
        worker.run()

        self.assertEqual(errors, ["应用用例构造失败: request assembly failed"])
        self.assertIsNone(worker.service)

    def test_measurement_construction_failure_retains_unreleased_port(self):
        port = object()
        primary = RuntimeError("assembly failed")
        primary.unreleased_port = port
        cases = (CableLossWorker, DriverMappingWorker, AmplifierWorker)
        for worker_type in cases:
            with self.subTest(worker=worker_type.__name__):
                worker = worker_type(
                    prepared_run=self._contract_run(),
                    measurement_factory=lambda *_args, **_kwargs: (_ for _ in ()).throw(primary),
                )
                worker.run()
                self.assertIs(worker.unreleased_port, port)

    def test_construction_cancellation_without_unreleased_port_emits_stopped(self):
        for worker_type in (CableLossWorker, DriverMappingWorker, AmplifierWorker):
            with self.subTest(worker=worker_type.__name__):
                def cancel_during_construction(*_args, **_kwargs):
                    worker.cancellation_token.request_stop(reason="构造期间停止")
                    worker.cancellation_token.raise_if_cancelled()

                worker = worker_type(
                    prepared_run=self._contract_run(),
                    measurement_factory=cancel_during_construction,
                )
                errors = []
                stopped = []
                worker.signals.error.connect(errors.append)
                worker.signals.stopped.connect(stopped.append)

                worker.run()

                self.assertEqual(errors, [])
                self.assertEqual(stopped, ["构造期间停止"])

    def test_construction_failure_after_stop_keeps_unreleased_port_visible(self):
        for worker_type in (CableLossWorker, DriverMappingWorker, AmplifierWorker):
            with self.subTest(worker=worker_type.__name__):
                port = object()
                primary = RuntimeError("assembly failed after stop")
                primary.unreleased_port = port
                errors = []
                stopped = []

                def fail_after_stop(*_args, **_kwargs):
                    worker.stop()
                    raise primary

                worker = worker_type(
                    prepared_run=self._contract_run(),
                    measurement_factory=fail_after_stop,
                )
                worker.signals.error.connect(errors.append)
                worker.signals.stopped.connect(stopped.append)
                worker.run()

                self.assertEqual(
                    errors,
                    [f"应用用例构造失败: {primary}"],
                )
                self.assertEqual(stopped, [])
                self.assertIs(worker.unreleased_port, port)

    def test_measurement_construction_failure_does_not_close_injected_port(self):
        class _Port:
            def __init__(self):
                self.close_calls = []

            def close_all(self, *, close_rf=False):
                self.close_calls.append(close_rf)

        port = _Port()
        errors = []
        worker = DriverMappingWorker(
            measurement_port=port,
            prepared_run=self._contract_run(),
            measurement_factory=lambda *_args, **_kwargs: (_ for _ in ()).throw(
                RuntimeError("assembly failed")
            ),
        )
        worker.signals.error.connect(errors.append)
        worker.run()

        self.assertEqual(errors, ["应用用例构造失败: assembly failed"])
        self.assertEqual(port.close_calls, [])
        self.assertIsNone(worker.measurement_port)

    def test_running_cancellation_with_unreleased_port_is_an_error_for_all_workers(self):
        for worker_type in (CableLossWorker, DriverMappingWorker, AmplifierWorker):
            with self.subTest(worker=worker_type.__name__):
                port = object()
                worker = worker_type(prepared_run=self._contract_run(), measurement_factory=Mock())

                class UnconfirmedService:
                    last_partial_result = None
                    cleanup_calls = 0

                    def set_step_pause_callback(self, _callback):
                        pass

                    def measure_all_frequencies(self):
                        self.cleanup_calls += 1
                        worker.cancellation_token.request_stop(reason="用户停止")
                        try:
                            worker.cancellation_token.raise_if_cancelled()
                        except Exception as error:
                            error.unreleased_port = port
                            raise

                service = UnconfirmedService()
                worker.measurement_factory = lambda *_args, **_kwargs: service
                errors = []
                stopped = []
                worker.signals.error.connect(errors.append)
                worker.signals.stopped.connect(stopped.append)

                worker.run()

                self.assertEqual(service.cleanup_calls, 1)
                self.assertIs(worker.unreleased_port, port)
                self.assertEqual(stopped, [])
                self.assertEqual(len(errors), 1)
                self.assertIn("用户停止", errors[0])

    def test_stop_before_run_only_sets_shared_cancellation_token(self):
        for worker_type in (CableLossWorker, DriverMappingWorker, AmplifierWorker):
            with self.subTest(worker=worker_type.__name__):
                worker = worker_type(prepared_run=self._contract_run(), measurement_factory=Mock())
                service = Mock()
                worker._service = service

                worker.stop()

                self.assertTrue(worker.cancellation_token.is_cancelled)
                self.assertEqual(worker.cancellation_token.reason, "用户停止")
                service.stop_measurement.assert_not_called()

    def test_measurement_workers_share_token_and_stop_wakes_service_wait(self):
        class _BlockingService:
            def __init__(self):
                self.last_result = None
                self.entered = threading.Event()
                self.stop_called = threading.Event()
                self.cleanup_thread = None

            def stop_measurement(self):
                self.cleanup_thread = threading.get_ident()
                self.stop_called.set()

            def set_step_pause_callback(self, _callback):
                pass

            def measure_all_frequencies(self):
                self.entered.set()
                self.token.wait(5)

        for worker_type in (CableLossWorker, DriverMappingWorker, AmplifierWorker):
            with self.subTest(worker=worker_type.__name__):
                service = _BlockingService()
                factory_tokens = []
                stopped = []

                def factory(*_args, **kwargs):
                    token = kwargs["cancellation_token"]
                    factory_tokens.append(token)
                    service.token = token
                    return service

                worker = worker_type(
                    prepared_run=self._contract_run(),
                    sleep_fn=lambda _: None,
                    measurement_factory=factory,
                )
                worker.signals.stopped.connect(stopped.append)
                worker.start()
                try:
                    self.assertTrue(service.entered.wait(1))
                    self.assertEqual(factory_tokens, [worker.cancellation_token])

                    started = time.monotonic()
                    worker.stop()
                    self.assertLess(time.monotonic() - started, 0.5)
                    self.assertFalse(service.stop_called.is_set())
                    self.assertTrue(worker.wait(1000))
                finally:
                    worker.stop()
                    worker.wait(1000)

                QCoreApplication.processEvents()
                self.assertFalse(worker.isRunning())
                self.assertFalse(service.stop_called.is_set())
                self.assertEqual(stopped, ["用户停止"])

    def test_cable_loss_stop_wakes_checkpoint_without_synchronous_service_call(self):
        path1_done = threading.Event()
        service = _CableService(path1_done)
        worker = CableLossWorker(
            prepared_run=self._contract_run(),
            sleep_fn=lambda _: None,
            measurement_factory=lambda *_args, **_kwargs: service,
        )
        stopped = []
        worker.signals.stopped.connect(stopped.append)
        worker.start()
        try:
            self.assertTrue(path1_done.wait(1))
            deadline = time.monotonic() + 1
            while not worker._waiting_for_continue and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(worker._waiting_for_continue)

            worker.stop()

            self.assertFalse(service.stop_called.is_set())
            self.assertTrue(worker.wait(1000))
        finally:
            worker.stop()
            worker.wait(1000)

        QCoreApplication.processEvents()
        self.assertFalse(worker.isRunning())
        self.assertNotEqual(service.finish_thread, threading.get_ident())
        self.assertEqual(stopped, ["用户停止"])

    def test_driver_mapping_stop_before_run_skips_measurement(self):
        worker = DriverMappingWorker(prepared_run=None, sleep_fn=lambda _: None, measurement_factory=Mock())
        stopped = []
        worker.signals.stopped.connect(stopped.append)
        worker.stop()

        factory = worker.measurement_factory
        worker.run()

        factory.assert_not_called()
        self.assertEqual(stopped, ["用户停止"])
        self.assertIsNone(worker.service)

    def test_driver_mapping_stop_during_run_contract_validation_skips_measurement(self):
        """运行契约校验期间收到停止请求时，不得继续创建测量服务。"""
        worker = DriverMappingWorker(prepared_run=None, sleep_fn=lambda _: None, measurement_factory=Mock())
        stopped = []
        worker.signals.stopped.connect(stopped.append)
        worker.prepared_run = _StopDuringValidation(worker)

        with patch.object(worker, "measurement_factory") as factory:
            worker.run()

        factory.assert_not_called()
        self.assertEqual(stopped, ["用户停止"])
        self.assertIsNone(worker.service)

    def test_driver_mapping_stop_after_assembly_enters_cancellation_path(self):
        worker = DriverMappingWorker(
            prepared_run=self._contract_run(),
            sleep_fn=lambda _: None,
            measurement_factory=Mock(),
        )
        service = _CancellableService()
        stopped = []
        worker.signals.stopped.connect(stopped.append)

        def create_and_stop(*_args, **kwargs):
            service.token = kwargs["cancellation_token"]
            worker.stop()
            return service

        with patch.object(
            worker, "measurement_factory", side_effect=create_and_stop
        ):
            worker.run()

        self.assertEqual(service.measure_calls, 1)
        self.assertEqual(service.cleanup_calls, 1)
        self.assertEqual(stopped, ["用户停止"])

    def test_amplifier_stop_before_run_skips_measurement(self):
        worker = AmplifierWorker(prepared_run=None, sleep_fn=lambda _: None, measurement_factory=Mock())
        stopped = []
        worker.signals.stopped.connect(stopped.append)
        worker.stop()

        factory = worker.measurement_factory
        worker.run()

        factory.assert_not_called()
        self.assertEqual(stopped, ["用户停止"])

    def test_amplifier_stop_during_run_contract_validation_skips_assembly(self):
        """运行契约校验期间收到停止请求时，不得继续装配测量用例。"""
        worker = AmplifierWorker(prepared_run=None, sleep_fn=lambda _: None, measurement_factory=Mock())
        stopped = []
        worker.signals.stopped.connect(stopped.append)
        worker.prepared_run = _StopDuringValidation(worker)

        with patch.object(worker, "measurement_factory") as factory:
            worker.run()

        factory.assert_not_called()
        self.assertEqual(stopped, ["用户停止"])

    def test_amplifier_stop_after_assembly_enters_cancellation_path(self):
        worker = AmplifierWorker(
            prepared_run=self._contract_run(),
            sleep_fn=lambda _: None,
            measurement_factory=Mock(),
        )
        service = _CancellableService()
        stopped = []
        worker.signals.stopped.connect(stopped.append)

        def create_and_stop(*_args, **kwargs):
            service.token = kwargs["cancellation_token"]
            worker.stop()
            return service

        with patch.object(
            worker, "measurement_factory", side_effect=create_and_stop
        ):
            worker.run()

        self.assertEqual(service.measure_calls, 1)
        self.assertEqual(service.cleanup_calls, 1)
        self.assertEqual(stopped, ["用户停止"])

    def test_stopped_worker_emits_the_saved_partial_result_before_stopped(self):
        service = _CancellableService()
        service.last_partial_result = {"status": "cancelled", "results": {"1.0": {}}}
        worker = AmplifierWorker(
            prepared_run=self._contract_run(),
            sleep_fn=lambda _: None,
            measurement_factory=Mock(),
        )
        events = []
        worker.signals.result.connect(lambda value: events.append(("result", value)))
        worker.signals.stopped.connect(
            lambda reason: events.append(("stopped", reason))
        )

        def create_and_stop(*_args, **kwargs):
            service.token = kwargs["cancellation_token"]
            worker.stop()
            return service

        with patch.object(
            worker, "measurement_factory", side_effect=create_and_stop
        ):
            worker.run()

        self.assertEqual(
            events,
            [
                ("result", service.last_partial_result),
                ("stopped", "用户停止"),
            ],
        )

    def test_secondary_failure_after_stop_stays_a_stop(self):
        """停止后保存/清理的次生异常不得把终态改写成“测量失败”。"""

        class _StoppingThenFailing:
            def __init__(self):
                self.last_result = None

            def set_step_pause_callback(self, _callback):
                pass

            def measure_all_frequencies(self):
                worker.stop()
                raise RuntimeError("partial registry down")

        for worker_type in (CableLossWorker, DriverMappingWorker, AmplifierWorker):
            with self.subTest(worker=worker_type.__name__):
                service = _StoppingThenFailing()
                worker = worker_type(
                    prepared_run=self._contract_run(),
                    sleep_fn=lambda _: None,
                    measurement_factory=lambda *_args, **_kwargs: service,
                )
                events = []
                messages = []
                worker.signals.error.connect(lambda text: events.append(("error", text)))
                worker.signals.stopped.connect(
                    lambda reason: events.append(("stopped", reason))
                )
                worker.signals.message.connect(messages.append)

                worker.run()

                self.assertEqual(events, [("stopped", "用户停止")])
                self.assertTrue(any("partial registry down" in text for text in messages))

    def test_instrument_worker_closes_port_if_handoff_fails(self):
        class _Port:
            def __init__(self):
                self.close_calls = []

            def close_all(self, *, close_rf=False):
                self.close_calls.append(close_rf)

        port = _Port()
        worker = InstrumentWorker(
            self._contract_run(),
            sleep_fn=lambda _seconds: (_ for _ in ()).throw(OSError("handoff failed")),
            connect_factory=Mock(),
        )
        with patch.object(worker, "connect_factory", return_value=port):
            worker.run()
        self.assertEqual(port.close_calls, [True])
        self.assertIsNone(worker.measurement_port)

    def test_instrument_worker_without_a_run_never_connects(self):
        """连接仪器必须绑定运行契约：没有运行对象时不打开任何设备。"""
        worker = InstrumentWorker(None, sleep_fn=lambda _seconds: None, connect_factory=Mock())
        errors = []
        worker.signals.error.connect(errors.append)
        with patch.object(worker, "connect_factory") as connect:
            worker.run()
        connect.assert_not_called()
        self.assertIsNone(worker.measurement_port)
        self.assertEqual(errors, ["仪器连接失败: 仪器连接必须携带有效执行会话契约（PreparedRun）；请先完成配置并点击“连接仪器”"])

    def test_instrument_worker_rejects_the_legacy_positional_config_path(self):
        """旧调用形态（位置上传配置路径）不得冒充运行契约：必须明确失败。"""
        worker = InstrumentWorker("config.json", sleep_fn=lambda _seconds: None, connect_factory=Mock())
        errors = []
        worker.signals.error.connect(errors.append)
        with patch.object(worker, "connect_factory") as connect:
            worker.run()
        connect.assert_not_called()
        self.assertIsNone(worker.measurement_port)
        self.assertIn("必须携带有效执行会话契约（PreparedRun）", errors[0])

    def test_instrument_worker_accepts_explicit_connect_factory(self):
        class _Port:
            def close_all(self, *, close_rf=False):
                raise AssertionError("成功交接不应清理端口")

        port = _Port()
        results = []
        run = self._contract_run()

        def connect_factory(prepared):
            self.assertIs(prepared, run)
            return port

        worker = InstrumentWorker(
            run,
            sleep_fn=lambda _seconds: None,
            connect_factory=connect_factory,
        )
        worker.signals.result.connect(results.append)
        worker.run()

        self.assertEqual(results, [port])
        self.assertIs(worker.measurement_port, port)

    def test_instrument_worker_cancelled_before_start_skips_connection(self):
        connect = Mock()
        worker = InstrumentWorker(self._contract_run(), connect_factory=connect)
        stopped = []
        worker.signals.stopped.connect(stopped.append)
        worker.stop()
        worker.run()

        connect.assert_not_called()
        self.assertIsNone(worker.measurement_port)
        self.assertEqual(stopped, ["用户停止"])

    def test_shared_instrument_worker_stops_after_connecting_before_handoff(self):
        class _Port:
            def __init__(self):
                self.close_calls = []

            def close_all(self, *, close_rf=False):
                self.close_calls.append(close_rf)

        port = _Port()
        worker = InstrumentWorker(
            self._contract_run(),
            sleep_fn=lambda _seconds: worker.stop(),
            connect_factory=Mock(),
        )
        stopped = []
        worker.signals.stopped.connect(stopped.append)
        with patch.object(worker, "connect_factory", return_value=port):
            worker.run()
        self.assertEqual(port.close_calls, [True])
        self.assertIsNone(worker.measurement_port)
        self.assertIsNone(worker.unreleased_port)
        self.assertEqual(stopped, ["用户停止"])

    def test_instrument_worker_keeps_port_when_stop_cleanup_is_unconfirmed(self):
        class _Port:
            def __init__(self):
                self.close_calls = 0

            def close_all(self, *, close_rf=False):
                self.close_calls += 1
                return [RuntimeError("RF 未确认关闭")]

        port = _Port()
        worker = InstrumentWorker(
            self._contract_run(), sleep_fn=lambda _seconds: None, connect_factory=Mock()
        )
        stopped = []
        messages = []
        worker.signals.stopped.connect(stopped.append)
        worker.signals.message.connect(messages.append)

        def connect(_run):
            worker.stop()
            return port

        with patch.object(worker, "connect_factory", side_effect=connect):
            worker.run()

        # 关闭未确认时不能丢引用：协调器必须能看到它并转入人工清理。
        self.assertIs(worker.unreleased_port, port)
        self.assertIsNone(worker.measurement_port)
        self.assertEqual(stopped, ["用户停止"])
        self.assertTrue(any("仪器关闭未确认" in message for message in messages))

    def test_instrument_worker_keeps_port_when_failure_cleanup_is_unconfirmed(self):
        class _Port:
            def __init__(self):
                self.close_calls = 0

            def close_all(self, *, close_rf=False):
                self.close_calls += 1
                return [RuntimeError("电源仍在输出")]

        port = _Port()
        worker = InstrumentWorker(
            self._contract_run(),
            sleep_fn=lambda _seconds: (_ for _ in ()).throw(OSError("handoff failed")),
            connect_factory=Mock(),
        )
        errors = []
        worker.signals.error.connect(errors.append)
        with patch.object(worker, "connect_factory", return_value=port):
            worker.run()

        self.assertIs(worker.unreleased_port, port)
        self.assertIsNone(worker.measurement_port)
        self.assertEqual(port.close_calls, 1)
        self.assertTrue(errors)


if __name__ == "__main__":
    unittest.main()
