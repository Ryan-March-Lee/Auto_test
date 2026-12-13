"""线损路径 2 等待点的真实线程取消收尾契约。"""

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

from application.dto import CableLossMeasurementRequest
from application.measurements import CableLossUseCase
from application.ports.measurement_session import CleanupRecord, CleanupStepStatus
from presentation.qt.workers import CableLossWorker
from tests.contract_doubles import RecordingStageRecorder, contract_run


class _Instrument:
    def __init__(self, *, block_measurement_at=None):
        self.measured = 0
        self.block_measurement_at = block_measurement_at
        self.measurement_entered = threading.Event()
        self.measurement_release = threading.Event()
        self.rf_on_entered = threading.Event()
        self.threads = []

    def set_frequency(self, _frequency):
        pass

    def set_power(self, _power):
        pass

    def rf_output_on(self):
        self.rf_on_entered.set()

    def set_center_frequency(self, _frequency):
        pass

    def set_span(self, _span):
        pass

    def measure_power_with_average(self):
        self.threads.append(threading.get_ident())
        self.measured += 1
        if self.measured == self.block_measurement_at:
            self.measurement_entered.set()
            if not self.measurement_release.wait(5):
                raise RuntimeError("测试未释放测量边界")
        return -10.0

    def rf_output_off(self):
        pass

    def close_all(self, close_rf=False):
        return []


class _BlockingCleanup:
    def __init__(self):
        self.calls = []
        self.threads = []
        self.entered = threading.Event()
        self.release = threading.Event()

    def cleanup(self, *, power_cleanup=None, release_resources=True):
        self.threads.append(threading.get_ident())
        self.calls.append((power_cleanup, release_resources))
        self.entered.set()
        if not self.release.wait(5):
            raise RuntimeError("测试未释放清理边界")
        return CleanupRecord(
            rf_output=CleanupStepStatus.PERFORMED,
            power_supplies=CleanupStepStatus.PERFORMED,
            resources=CleanupStepStatus.PERFORMED,
        )


class _BlockingRecorder(RecordingStageRecorder):
    def __init__(self):
        super().__init__("run-cable")
        self.save_entered = threading.Event()
        self.save_release = threading.Event()
        self.save_threads = []
        self.cancel_threads = []

    def save_partial(self, stage, payload, **kwargs):
        self.save_threads.append(threading.get_ident())
        self.save_entered.set()
        if not self.save_release.wait(5):
            raise RuntimeError("测试未释放部分结果保存边界")
        return super().save_partial(stage, payload, **kwargs)

    def cancel(self, stage, reason=None, *, cleanup=None, now=None, operation_id=None):
        self.cancel_threads.append(threading.get_ident())
        return super().cancel(
            stage, reason, cleanup=cleanup, now=now, operation_id=operation_id
        )


class _DiskWritingRecorder(_BlockingRecorder):
    """在 worker 内执行真实文件写入，验证线程归属不止于替身调用边界。"""

    def __init__(self, directory):
        super().__init__()
        self.directory = directory
        self.write_threads = []

    def save_partial(self, stage, payload, **kwargs):
        self.save_threads.append(threading.get_ident())
        self.save_entered.set()
        if not self.save_release.wait(5):
            raise RuntimeError("测试未释放部分结果保存边界")
        path = self.directory / (kwargs.get("result_path") or f"results/{stage}_partial.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.write_threads.append(threading.get_ident())
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        self.partials.append((stage, payload, str(path)))
        return SimpleNamespace(path=str(path))


class _StageRepository:
    def save(self, stage, result):
        raise AssertionError("停止等待点不得提交正式阶段结果")


class _ResultRepository:
    def save(self, result, **kwargs):
        raise AssertionError("停止等待点不得提交正式测量结果")


def _use_case_factory(instrument, cleanup, recorder, frequencies, *, sleep_fn=None):
    use_cases = []

    def factory(*_args, **kwargs):
        request = CableLossMeasurementRequest(
            configuration={
                "test_frequencies": list(frequencies),
                "attenuator": {"type": "10dB"},
                "driver_enabled": True,
            },
            context=SimpleNamespace(run_id="run-cable"),
            run_directory=Path("run-directory"),
            measurement_port=instrument,
            stage_recorder=recorder,
            safety_cleanup=cleanup,
            cancellation_token=kwargs["cancellation_token"],
            result_repository=_ResultRepository(),
            stage_result_repository=_StageRepository(),
            safety_options={"owns_measurement_port": True},
        )
        use_case = CableLossUseCase(request, sleep_fn=sleep_fn or (lambda _: None))
        use_cases.append(use_case)
        return use_case

    return factory, use_cases


class CableLossWaitCancellationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 同一进程后续的关窗用例需要 QWidget，不能先创建纯 QCoreApplication。
        cls.qt_app = QApplication.instance() or QApplication([])

    def test_stop_during_simulation_settle_wakes_worker_without_reading(self):
        from application.measurements.timing import simulation_sleep_fn

        instrument = _Instrument()
        cleanup = _BlockingCleanup()
        recorder = _BlockingRecorder()
        factory, _use_cases = _use_case_factory(
            instrument,
            cleanup,
            recorder,
            frequencies=(1.0,),
            sleep_fn=simulation_sleep_fn(1.0),
        )
        worker = CableLossWorker(
            prepared_run=contract_run(), measurement_factory=factory
        )
        worker.signals.stopped.connect(lambda _reason: None)
        worker.start()
        try:
            self.assertTrue(instrument.rf_on_entered.wait(2))
            started = time.monotonic()
            worker.stop()
            self.assertTrue(cleanup.entered.wait(1))
            self.assertLess(time.monotonic() - started, 0.8)
            cleanup.release.set()
            self.assertTrue(worker.wait(2000))
            self.assertEqual(instrument.measured, 0)
            self.assertEqual(len(cleanup.calls), 1)
            self.assertEqual(len(recorder.cancelled), 1)
        finally:
            cleanup.release.set()
            recorder.save_release.set()
            worker.stop()
            worker.wait(2000)
            QCoreApplication.processEvents()

    def test_waiting_stop_finishes_once_in_worker_before_stopped(self):
        gui_thread = threading.get_ident()
        instrument = _Instrument()
        cleanup = _BlockingCleanup()
        recorder = _BlockingRecorder()
        factory, use_cases = _use_case_factory(
            instrument, cleanup, recorder, frequencies=(1.0,)
        )
        worker = CableLossWorker(
            prepared_run=contract_run(),
            sleep_fn=lambda _: None,
            measurement_factory=factory,
        )
        signals = []
        worker.signals.result.connect(lambda result: signals.append(("result", result)))
        worker.signals.stopped.connect(lambda reason: signals.append(("stopped", reason)))
        worker.signals.error.connect(lambda error: signals.append(("error", error)))
        worker.start()
        try:
            deadline = time.monotonic() + 2
            while not worker._waiting_for_continue and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(worker._waiting_for_continue)
            self.assertEqual(instrument.measured, 1)

            worker.stop()
            # 即使继续通知与停止竞争，也必须只走取消分支，不测量路径 2。
            worker.continue_stage2_measurement()

            self.assertTrue(cleanup.entered.wait(1))
            self.assertTrue(worker.isRunning())
            self.assertEqual(signals, [])
            self.assertNotEqual(cleanup.calls, [])
            cleanup.release.set()

            # 路径 1 等待点尚无“两条路径都完成”的频点，按既有部分结果
            # 契约不写盘，但仍必须完成 cancelled 记账后再发 stopped。
            self.assertTrue(worker.wait(2000))
        finally:
            cleanup.release.set()
            recorder.save_release.set()
            worker.stop()
            worker.wait(2000)
            QCoreApplication.processEvents()

        self.assertFalse(worker.isRunning())
        self.assertEqual(len(use_cases), 1)
        self.assertEqual(instrument.measured, 1)
        self.assertEqual(len(cleanup.calls), 1)
        self.assertNotEqual(cleanup.threads[0], gui_thread)
        self.assertEqual(recorder.partials, [])
        self.assertEqual(len(recorder.cancelled), 1)
        self.assertEqual(len(recorder.cancelled_cleanup), 1)
        self.assertEqual(cleanup.threads, recorder.cancel_threads)
        self.assertNotEqual(recorder.cancel_threads[0], gui_thread)
        self.assertEqual(recorder.cancelled_cleanup[0][1].state.value, "succeeded")
        self.assertEqual([name for name, _value in signals], ["stopped"])
        self.assertEqual(signals[0][1], "用户停止")

    def test_path2_stop_saves_partial_in_worker_before_stopped(self):
        gui_thread = threading.get_ident()
        instrument = _Instrument(block_measurement_at=4)
        cleanup = _BlockingCleanup()
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        recorder = _DiskWritingRecorder(Path(temporary_directory.name))
        factory, use_cases = _use_case_factory(
            instrument, cleanup, recorder, frequencies=(1.0, 2.0)
        )
        worker = CableLossWorker(
            prepared_run=contract_run(),
            sleep_fn=lambda _: None,
            measurement_factory=factory,
        )
        signals = []
        worker.signals.result.connect(lambda result: signals.append(("result", result)))
        worker.signals.stopped.connect(lambda reason: signals.append(("stopped", reason)))
        worker.signals.error.connect(lambda error: signals.append(("error", error)))
        worker.start()
        try:
            deadline = time.monotonic() + 2
            while not worker._waiting_for_continue and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(worker._waiting_for_continue)
            worker.continue_stage2_measurement()
            self.assertTrue(instrument.measurement_entered.wait(1))
            self.assertEqual(instrument.measured, 4)

            worker.stop()
            # 仪表读数是不可中断的同步调用；返回后服务才在安全边界观察取消。
            instrument.measurement_release.set()

            self.assertTrue(cleanup.entered.wait(1))
            self.assertTrue(worker.isRunning())
            self.assertEqual(signals, [])
            cleanup.release.set()
            self.assertTrue(recorder.save_entered.wait(1))
            self.assertTrue(worker.isRunning())
            self.assertEqual(signals, [])
            recorder.save_release.set()
            self.assertTrue(worker.wait(2000))
        finally:
            instrument.measurement_release.set()
            cleanup.release.set()
            recorder.save_release.set()
            worker.stop()
            worker.wait(2000)
            QCoreApplication.processEvents()

        self.assertFalse(worker.isRunning())
        self.assertEqual(len(use_cases), 1)
        self.assertEqual(len(cleanup.calls), 1)
        self.assertEqual(len(recorder.partials), 1)
        self.assertEqual(len(recorder.cancelled), 1)
        self.assertEqual(len(recorder.cancelled_cleanup), 1)
        self.assertEqual(cleanup.threads, recorder.save_threads)
        self.assertEqual(recorder.save_threads, recorder.write_threads)
        self.assertEqual(recorder.save_threads, recorder.cancel_threads)
        self.assertNotEqual(recorder.save_threads[0], gui_thread)
        self.assertNotEqual(recorder.write_threads[0], gui_thread)
        self.assertNotEqual(recorder.cancel_threads[0], gui_thread)
        saved_path = Path(recorder.partials[0][2])
        self.assertTrue(saved_path.is_file())
        self.assertEqual(json.loads(saved_path.read_text(encoding="utf-8"))["status"], "cancelled")
        self.assertTrue(instrument.threads)
        self.assertTrue(all(thread != gui_thread for thread in instrument.threads))
        self.assertEqual(recorder.cancelled_cleanup[0][1].state.value, "succeeded")
        self.assertEqual([name for name, _value in signals], ["result", "stopped"])
        self.assertIs(signals[0][1], use_cases[0].last_partial_result)
        self.assertEqual(signals[1][1], "用户停止")


if __name__ == "__main__":
    unittest.main()
