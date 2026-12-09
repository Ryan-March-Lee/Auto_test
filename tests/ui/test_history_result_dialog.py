"""选择历史结果对话框：只读列表、选中加载与失败提示。"""

import os
import threading
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QDialog
from shiboken6 import isValid

from application.dto import AmplifierFrequencyResult, AmplifierMeasurementResult
from application.ports.gui_data_service import LoadedResultDto, ResultFileDto
from presentation.qt.history_result_dialog import HistoryResultDialog
from presentation.qt.history_view_model import HistoryViewModel
from tests.support.background_task_controls import GuiHeartbeat, pump_until
from tests.support.qt_cleanup import destroy_widgets


def _wait_until(predicate, timeout_ms=3000):
    return pump_until(predicate, timeout_ms=timeout_ms)


RUN_ID = "20261028T010203Z_abcdef12"
CREATED_AT = datetime(2026, 10, 28, 1, 2, 3, tzinfo=timezone.utc)
RESULT_ID = f"run::{RUN_ID}::results/amplifier_measurement.json"


def _result_file() -> ResultFileDto:
    return ResultFileDto(
        result_id=RESULT_ID,
        filename="amplifier_measurement.json",
        file_type="功放测试",
        modified_at=CREATED_AT,
        run_id=RUN_ID,
    )


def _loaded_dto(result_id: str = RESULT_ID) -> LoadedResultDto:
    result = AmplifierMeasurementResult(
        run_id=RUN_ID,
        frequencies=(
            AmplifierFrequencyResult(
                frequency_ghz="5.2",
                sweep_data={"input_power_dut": [-10.0], "output_power_dut": [1.0]},
            ),
        ),
    )
    return LoadedResultDto(result_id, "amplifier_measurement.json", result)


class _Query:
    """按给定行返回结果描述；读取失败可由 ``failure`` 注入。"""

    def __init__(self, rows=(), *, failure=None, load_failure=None):
        self.rows = tuple(rows)
        self.failure = failure
        self.load_failure = load_failure
        self.loaded_ids: list[str] = []

    def list_results(self):
        if self.failure is not None:
            raise self.failure
        return list(self.rows)

    def load(self, result_id):
        if self.load_failure is not None:
            raise self.load_failure
        self.loaded_ids.append(result_id)
        return _loaded_dto(result_id)

    def read_bytes(self, result_id):  # pragma: no cover - 对话框不导出
        raise AssertionError("选择对话框不读取结果字节")


class _BlockingQuery(_Query):
    def __init__(self):
        super().__init__([_result_file()])
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.load_calls = 0

    def load(self, result_id):
        self.load_calls += 1
        self.started.set()
        try:
            self.release.wait(3.0)
            return super().load(result_id)
        finally:
            self.finished.set()


class _BlockingListQuery(_Query):
    def __init__(self):
        super().__init__([_result_file()])
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.list_calls = 0

    def list_results(self):
        self.list_calls += 1
        self.started.set()
        try:
            self.release.wait(3.0)
            return list(self.rows)
        finally:
            self.finished.set()


class _WrongIdentityQuery(_Query):
    def load(self, result_id):
        super().load(result_id)
        return LoadedResultDto("run::other::result.json", "other.json", _loaded_dto().result)


class _WrongTypeQuery(_Query):
    def load(self, result_id):
        super().load(result_id)
        return {"result_id": result_id}


class HistoryResultDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        for name in ("warning", "information", "critical"):
            patcher = patch(
                f"presentation.qt.history_result_dialog.QMessageBox.{name}"
            )
            setattr(self, f"{name}_dialog", patcher.start())
            self.addCleanup(patcher.stop)
        self.logs: list[str] = []

    def _cleanup_dialog(self, dialog, query):
        release = getattr(query, "release", None)
        if release is not None:
            release.set()
        if not _wait_until(lambda: not dialog._runner.busy):
            raise AssertionError("历史对话框测试任务未在有界时间内退出")
        if not dialog.done(QDialog.Rejected):
            raise AssertionError("历史对话框拒绝关闭；不得强制销毁")
        destroy_widgets(dialog)
        self.assertFalse(isValid(dialog))

    def _dialog(self, query) -> HistoryResultDialog:
        dialog = HistoryResultDialog(
            HistoryViewModel(query), log_callback=self.logs.append
        )
        self.addCleanup(self._cleanup_dialog, dialog, query)
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy), self.logs)
        return dialog

    def test_cleanup_releases_blocked_worker_before_closing(self):
        query = _BlockingQuery()
        dialog = HistoryResultDialog(HistoryViewModel(query), log_callback=self.logs.append)
        self.addCleanup(self._cleanup_dialog, dialog, query)
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy), self.logs)
        dialog.table.setCurrentCell(0, 0)
        dialog.accept()
        self.assertTrue(query.started.wait(1.0), self.logs)
        # 模拟用例在 release.set() 之前失败：清理必须先放行线程再公开关闭。
        self._cleanup_dialog(dialog, query)
        self.assertTrue(query.release.is_set())
        self.assertFalse(dialog._runner.busy)
        self.assertFalse(isValid(dialog))

    def test_cleanup_preserves_dialog_when_public_close_is_refused(self):
        query = _Query([_result_file()])
        dialog = HistoryResultDialog(HistoryViewModel(query), log_callback=self.logs.append)
        self.addCleanup(self._cleanup_dialog, dialog, query)
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy), self.logs)
        with patch.object(dialog, "_shutdown", side_effect=[False, True]):
            with self.assertRaisesRegex(AssertionError, "拒绝关闭"):
                self._cleanup_dialog(dialog, query)
            self.assertTrue(isValid(dialog), "拒绝关闭后必须保留窗口供重试")
            self.assertFalse(dialog._closed)
            self._cleanup_dialog(dialog, query)
            self.assertTrue(dialog._closed)
            self.assertFalse(isValid(dialog))

    def test_lists_results_with_type_source_and_modified_time(self):
        dialog = self._dialog(_Query([_result_file()]))

        self.assertEqual(dialog.table.rowCount(), 1)
        self.assertEqual(dialog.table.item(0, 0).text(), "amplifier_measurement.json")
        self.assertEqual(dialog.table.item(0, 1).text(), "功放测试")
        self.assertEqual(dialog.table.item(0, 2).text(), f"运行 {RUN_ID}")
        self.assertEqual(dialog.table.item(0, 3).text(), "2026-10-28 01:02:03")
        self.assertTrue(dialog.empty_hint.isHidden())
        self.assertFalse(dialog.load_button.isEnabled())

    def test_empty_list_shows_the_hint_and_keeps_load_disabled(self):
        dialog = self._dialog(_Query())

        self.assertEqual(dialog.table.rowCount(), 0)
        self.assertFalse(dialog.empty_hint.isHidden())
        self.assertFalse(dialog.load_button.isEnabled())

    def test_read_failure_clears_the_table_and_keeps_the_dialog_open(self):
        dialog = self._dialog(_Query([_result_file()], failure=OSError("目录不可读")))

        self.assertEqual(dialog.table.rowCount(), 0)
        self.assertFalse(dialog.empty_hint.isHidden())
        self.assertIn("读取历史结果失败", dialog.empty_hint.text())
        self.assertTrue(any("读取历史结果失败" in line for line in self.logs))

    def test_selecting_a_row_enables_loading_and_returns_the_formal_result(self):
        query = _Query([_result_file()])
        dialog = self._dialog(query)

        dialog.table.setCurrentCell(0, 0)
        self.assertTrue(dialog.load_button.isEnabled())
        dialog.accept()
        self.assertTrue(_wait_until(lambda: dialog.result() == QDialog.Accepted))

        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertIsNotNone(dialog.loaded_result)
        self.assertEqual(dialog.loaded_result.result_id, RESULT_ID)
        self.assertEqual(query.loaded_ids, [RESULT_ID])

    def test_accepted_signal_observes_the_loaded_result(self):
        query = _Query([_result_file()])
        dialog = self._dialog(query)
        dialog.table.setCurrentCell(0, 0)
        observed = []
        dialog.accepted.connect(
            lambda: observed.append(dialog.loaded_result)
        )

        dialog.accept()
        self.assertTrue(_wait_until(lambda: dialog.result() == QDialog.Accepted))

        self.assertEqual(len(observed), 1)
        self.assertIs(observed[0], dialog.loaded_result)
        self.assertEqual(observed[0].result_id, RESULT_ID)
        self.assertEqual(query.loaded_ids, [RESULT_ID])

    def test_accept_without_a_selection_warns_and_stays_open(self):
        dialog = self._dialog(_Query([_result_file()]))

        dialog.accept()
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy))

        self.assertIsNone(dialog.loaded_result)
        self.warning_dialog.assert_called_once()
        self.assertIn("请先选择", self.warning_dialog.call_args.args[2])

    def test_load_failure_warns_and_does_not_accept(self):
        dialog = self._dialog(
            _Query([_result_file()], load_failure=ValueError("结果已损坏"))
        )
        dialog.table.setCurrentCell(0, 0)

        dialog.accept()
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy))

        self.assertIsNone(dialog.loaded_result)
        self.warning_dialog.assert_called_once()
        self.assertIn("结果已损坏", self.warning_dialog.call_args.args[2])
        self.assertTrue(any("加载历史结果失败" in line for line in self.logs))

    def test_close_timeout_keeps_dialog_retryable_and_drops_late_load(self):
        query = _BlockingQuery()
        dialog = self._dialog(query)
        dialog.table.setCurrentCell(0, 0)
        dialog.accept()
        self.assertTrue(query.started.wait(1.0))

        dialog.reject()
        self.assertFalse(dialog._closed)
        self.assertTrue(dialog._runner.busy)
        query.release.set()
        self.assertTrue(_wait_until(lambda: not dialog._runner._thread.isRunning()))
        dialog.reject()
        self.assertEqual(dialog.result(), QDialog.Rejected)
        self.assertIsNone(dialog.loaded_result)

    def test_successful_refresh_restores_default_empty_hint_after_failure(self):
        query = _Query([_result_file()], failure=OSError("目录不可读"))
        dialog = self._dialog(query)
        self.assertIn("失败", dialog.empty_hint.text())
        query.failure = None
        query.rows = ()
        dialog.refresh()
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy))
        self.assertEqual(dialog.empty_hint.text(), "尚无历史结果：测量完成归档后结果会出现在这里。")

    def test_refresh_picks_up_a_newly_archived_result(self):
        query = _Query([_result_file()])
        dialog = self._dialog(query)
        self.assertEqual(dialog.table.rowCount(), 1)

        query.rows = (
            _result_file(),
            ResultFileDto(
                result_id=f"run::{RUN_ID}::results/second.json",
                filename="second.json",
                file_type="功放测试",
                modified_at=CREATED_AT,
                run_id=RUN_ID,
            ),
        )
        dialog.refresh()
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy))

        self.assertEqual(dialog.table.rowCount(), 2)
        self.assertEqual(dialog.table.item(1, 0).text(), "second.json")

    def test_slow_list_keeps_gui_responsive_and_submits_once(self):
        query = _BlockingListQuery()
        dialog = HistoryResultDialog(HistoryViewModel(query), log_callback=self.logs.append)
        self.addCleanup(self._cleanup_dialog, dialog, query)
        self.assertTrue(query.started.wait(1.0), self.logs)

        self.assertTrue(dialog._busy)
        self.assertFalse(dialog.refresh_button.isEnabled())
        self.assertFalse(dialog.table.isEnabled())
        self.assertFalse(dialog.load_button.isEnabled())
        with GuiHeartbeat() as heartbeat:
            previous = heartbeat.ticks
            self.assertTrue(heartbeat.wait_for_tick(previous), self.logs)
        dialog.refresh()
        self.assertEqual(query.list_calls, 1)

        query.release.set()
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy), self.logs)
        self.assertEqual(dialog.table.rowCount(), 1)
        self.assertTrue(dialog.refresh_button.isEnabled())
        self.assertTrue(dialog.table.isEnabled())

    def test_slow_load_disables_actions_and_duplicate_clicks_submit_once(self):
        query = _BlockingQuery()
        dialog = self._dialog(query)
        dialog.table.setCurrentCell(0, 0)
        dialog.load_button.click()
        self.assertTrue(query.started.wait(1.0), self.logs)

        self.assertFalse(dialog.refresh_button.isEnabled())
        self.assertFalse(dialog.table.isEnabled())
        self.assertFalse(dialog.load_button.isEnabled())
        with GuiHeartbeat() as heartbeat:
            previous = heartbeat.ticks
            self.assertTrue(heartbeat.wait_for_tick(previous), self.logs)
        dialog.accept()
        dialog.refresh()
        dialog.load_button.click()
        self.assertEqual(query.load_calls, 1)

        query.release.set()
        self.assertTrue(_wait_until(lambda: dialog.result() == QDialog.Accepted), self.logs)
        self.assertEqual(query.loaded_ids, [RESULT_ID])
        self.assertEqual(dialog.loaded_result.result_id, RESULT_ID)
        self.assertFalse(dialog._runner.busy)
        self.assertTrue(dialog._runner._shutdown)

    def test_mismatched_loaded_identity_keeps_dialog_open(self):
        dialog = self._dialog(_WrongIdentityQuery([_result_file()]))
        dialog.table.setCurrentCell(0, 0)
        dialog.accept()
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy), self.logs)

        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertIsNone(dialog.loaded_result)
        self.assertIn("其他结果", self.warning_dialog.call_args.args[2])
        self.assertTrue(dialog.load_button.isEnabled())

    def test_non_dto_load_result_keeps_dialog_open(self):
        dialog = self._dialog(_WrongTypeQuery([_result_file()]))
        dialog.table.setCurrentCell(0, 0)
        dialog.accept()
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy), self.logs)

        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertIsNone(dialog.loaded_result)
        self.assertIn("LoadedResultDto", self.warning_dialog.call_args.args[2])

    def test_done_timeout_keeps_dialog_retryable_and_drops_late_load(self):
        query = _BlockingQuery()
        dialog = self._dialog(query)
        dialog.table.setCurrentCell(0, 0)
        dialog.accept()
        self.assertTrue(query.started.wait(1.0), self.logs)

        self.assertFalse(dialog.done(QDialog.Rejected))
        self.assertFalse(dialog._closed)
        query.release.set()
        self.assertTrue(query.finished.wait(1.0), self.logs)
        self.app.processEvents()
        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertIsNone(dialog.loaded_result)

        self.assertTrue(dialog.done(QDialog.Rejected))
        self.assertEqual(dialog.result(), QDialog.Rejected)
        self.assertTrue(dialog._closed)

    def test_close_timeout_during_list_keeps_dialog_retryable(self):
        query = _BlockingListQuery()
        dialog = HistoryResultDialog(HistoryViewModel(query), log_callback=self.logs.append)
        self.addCleanup(self._cleanup_dialog, dialog, query)
        self.assertTrue(query.started.wait(1.0), self.logs)

        self.assertFalse(dialog.close())
        self.assertFalse(dialog._closed)
        query.release.set()
        self.assertTrue(query.finished.wait(1.0), self.logs)
        self.app.processEvents()
        self.assertEqual(dialog.table.rowCount(), 0)

        self.assertTrue(dialog.close())
        self.assertEqual(dialog.result(), QDialog.Rejected)
        self.assertEqual(dialog.table.rowCount(), 0)

    def test_destroyed_dialog_receives_no_late_load_callbacks(self):
        query = _BlockingQuery()
        dialog = HistoryResultDialog(HistoryViewModel(query), log_callback=self.logs.append)
        self.addCleanup(self._cleanup_dialog, dialog, query)
        try:
            self.assertTrue(_wait_until(lambda: not dialog._runner.busy), self.logs)
            dialog.table.setCurrentCell(0, 0)
            dialog.accept()
            self.assertTrue(query.started.wait(1.0), self.logs)

            # 让 worker 退出但不处理排队的成功回调，再关闭并销毁对话框。
            query.release.set()
            self.assertTrue(query.finished.wait(1.0), self.logs)
            dialog.reject()
            self.assertEqual(dialog.result(), QDialog.Rejected)
            destroy_widgets(dialog)
            self.assertFalse(isValid(dialog))
            count = len(self.logs)
            self.app.processEvents()
            self.assertIsNone(dialog.loaded_result)
            self.assertEqual(len(self.logs), count)
            # C++ 控件必须已销毁；PySide 包装对象可由信号关系继续持有，
            # 不作为控件泄漏判断依据。
            self.assertFalse(isValid(dialog))
        finally:
            query.release.set()
            if dialog is not None:
                if dialog._runner.busy:
                    dialog._runner.shutdown()
                destroy_widgets(dialog)


if __name__ == "__main__":
    unittest.main()
