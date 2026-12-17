"""H10：测试配置 QML 宿主与共享编辑会话的纯 UI 测试。

旧 Widgets 测试配置页及其混合宿主绑定已退役。宿主把共享的
``TestConfigurationForm.qml`` 挂进混合窗口，测试参数、扫描计划、只读/仿真门禁、
设备绑定与最终化入口都走共享 ``TestEditSession`` / ``ConfigurationFormAdapter`` /
``ConfigurationViewModel``。这里覆盖宿主兼容面、事务回填与 QML 状态投影。
"""

import copy
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtWidgets import QApplication

from application.device_binding import ApplyDeviceSelectionRequest
from presentation.qt.config_projection import ConfigBackfillError
from presentation.qt.quick.host import QuickHost
from presentation.qt.test_configuration_host import TestConfigurationHost
from tests.support.gui_contract_doubles import fully_valid_gui_config
from tests.support.qt_cleanup import destroy_widgets
from tests.support.quick_controls import quick_control


def apply_devices(host, assignments):
    """提交一次设备勾选；宿主只接受命令 DTO。"""
    return host.apply_device_selection(
        ApplyDeviceSelectionRequest.from_assignments(assignments)
    )


class ConfigurationHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_host(self, config=None, **extra):
        if config is None:
            config = {
                "test_frequencies": [1.0],
                "instruments": {"power_supplies": {}},
            }
        config = copy.deepcopy(config)
        config.update(extra)
        host = TestConfigurationHost(config)
        host.resize(1000, 800)
        host.show()
        self.addCleanup(destroy_widgets, host)
        self.app.processEvents()
        return host

    def quick_host(self, host):
        quick = host.findChild(QuickHost)
        self.assertIsNotNone(quick)
        self.assertEqual(quick.status(), QuickHost.Status.Ready, quick.errors())
        return quick

    # ---- 生命周期、只读与仿真 ---------------------------------------------

    def test_host_embeds_the_shared_qml_form_and_labels(self):
        host = self.make_host()
        quick = self.quick_host(host)
        self.assertEqual(quick_control(quick, "testConfigurationForm").objectName(), "testConfigurationForm")
        self.assertIsNotNone(quick_control(quick, "configurationBack"))
        self.assertIsNotNone(quick_control(quick, "configurationSave"))
        self.assertIsNotNone(quick_control(quick, "configurationFinalize"))
        labels = host.session.labels
        self.assertEqual(labels["freq_start"], "起始频率 (GHz)")
        self.assertEqual(labels["max_input_power"], "DUT最大输入功率 (dBm)")
        self.assertEqual(host.session.choices["compression"], ["1dB", "3dB", "5dB"])

    def test_host_implements_page_lifecycle_hooks(self):
        host = self.make_host()
        controller = object()
        self.assertIs(host.build_ui(), host)
        host.bind_controller(controller)
        self.assertIs(host.controller, controller)
        host.on_activated()
        host.on_deactivated()
        host.close()
        host.close()
        self.assertIsNone(host.controller)
        with self.assertRaises(TypeError):
            host.bind_controller(None)

    def test_read_only_blocks_editing_saving_and_finalizing_but_keeps_back(self):
        host = self.make_host(fully_valid_gui_config())
        saves, finalizes = [], []
        host.save_requested.connect(lambda: saves.append(True))
        host.finalize_run_requested.connect(lambda: finalizes.append(True))
        reason = "1.0 配置只能查看，不能保存；请按当前模板重新创建配置"

        host.set_read_only(reason)

        state = host.state
        self.assertIn("重新创建", state["readOnly"])
        self.assertFalse(state["editable"])
        self.assertFalse(state["finalize"])
        self.assertTrue(state["back"])
        host.request_save()
        host.request_finalize_run()
        host.session.edit("freq_start", "12")
        self.assertEqual(saves, [])
        self.assertEqual(finalizes, [])
        self.assertEqual(host.session.fields["freq_start"], "2.4")
        notice = quick_control(self.quick_host(host), "testConfigurationReadOnlyNotice")
        self.assertIn("当前配置只读", notice.property("text"))
        self.assertIn("重新创建", notice.property("text"))
        self.assertTrue(notice.property("visible"))

        host.set_read_only(None)
        state = host.state
        self.assertEqual(state["readOnly"], "")
        self.assertTrue(state["editable"])
        self.assertTrue(state["finalize"])
        self.assertTrue(state["back"])
        self.assertFalse(notice.property("visible"))

    def test_mock_simulation_mode_locks_edit_and_save_but_keeps_finalize(self):
        host = self.make_host(fully_valid_gui_config())
        saves, finalizes = [], []
        host.save_requested.connect(lambda: saves.append(True))
        host.finalize_run_requested.connect(lambda: finalizes.append(True))

        host.set_simulation_mode(True, "Mock 模拟配置：参数固定只读")

        state = host.state
        self.assertIn("Mock", state["simulation"])
        self.assertFalse(state["editable"])
        self.assertTrue(state["finalize"])
        self.assertEqual(state["finalizeText"], "进入仿真运行")
        self.assertTrue(state["back"])
        host.request_save()
        host.request_finalize_run()
        self.assertEqual(saves, [])
        self.assertEqual(finalizes, [True])
        notice = quick_control(self.quick_host(host), "testConfigurationSimulationNotice")
        self.assertIn("Mock", notice.property("text"))
        self.assertTrue(notice.property("visible"))

        host.set_simulation_mode(False)
        self.assertEqual(host.state["simulation"], "")
        self.assertTrue(host.state["editable"])
        self.assertTrue(host.state["finalize"])
        self.assertFalse(notice.property("visible"))

    def test_version_read_only_and_mock_simulation_stay_independent(self):
        host = self.make_host(fully_valid_gui_config())

        host.set_read_only("1.0 配置只能查看")
        host.set_simulation_mode(True, "Mock 模拟配置")
        self.assertFalse(host.state["editable"])
        self.assertFalse(host.state["finalize"])

        host.set_simulation_mode(False)
        self.assertFalse(host.state["editable"])
        self.assertFalse(host.state["finalize"])
        self.assertEqual(host.state["readOnly"], "1.0 配置只能查看")

        host.set_read_only(None)
        self.assertTrue(host.state["editable"])
        self.assertTrue(host.state["finalize"])

    # ---- 驱动模式、参数往返与校验 -----------------------------------------

    def test_driver_mode_emits_change_signal_and_projects_qml_state(self):
        host = self.make_host()
        changes = []
        host.driver_mode_changed.connect(changes.append)

        host.set_test_mode(False)
        self.assertEqual(changes[-1], False)
        self.assertFalse(host.state["driver"])
        host.set_test_mode(True)
        self.assertEqual(changes[-1], True)
        self.assertTrue(host.state["driver"])
        self.assertTrue(host.driver_mode_requested())
        group = quick_control(self.quick_host(host), "testConfigurationDriverGroup")
        self.assertTrue(group.property("visible"))

    def test_driver_gain_and_max_input_power_round_trip_through_config(self):
        host = self.make_host(fully_valid_gui_config())
        host.set_test_mode(True)
        host.session.edit("driver_gain", "31.5")
        host.session.edit("driver_max_input_power", "7.5")
        self.assertTrue(host.validate())

        built = host.build_config()
        self.assertEqual(built["driver_mode"]["enabled"], True)
        self.assertEqual(built["driver_mode"]["estimated_gain_db"], 31.5)
        self.assertEqual(built["driver_mode"]["max_input_power"], 7.5)

        reopened = self.make_host({})
        reopened.apply_config(built)
        self.assertTrue(reopened.driver_mode_requested())
        self.assertEqual(reopened.session.fields["driver_gain"], "31.5")
        self.assertEqual(reopened.session.fields["driver_max_input_power"], "7.5")
        self.assertEqual(reopened.build_config()["driver_mode"], built["driver_mode"])

    def test_driver_values_are_required_and_invalid_text_is_marked(self):
        host = self.make_host(fully_valid_gui_config())
        host.set_test_mode(True)
        host.session.edit("driver_gain", "nan")
        host.session.edit("driver_max_input_power", "-")

        self.assertTrue(host.session.invalid["driver_gain"])
        self.assertTrue(host.session.invalid["driver_max_input_power"])
        self.assertFalse(host.validate())
        failures = []
        host.validation_failed.connect(failures.append)
        self.assertFalse(host.validate())
        self.assertTrue(failures)
        self.assertIn("驱动功放预估增益", failures[-1])
        self.assertIn("驱放最大输入功率", failures[-1])

    def test_invalid_frequency_blocks_save_and_keeps_previous_list(self):
        host = self.make_host(fully_valid_gui_config())
        saves = []
        host.save_requested.connect(lambda: saves.append(True))
        host.session.edit("freq_stop", "99")

        self.assertTrue(host.session.previews["frequencyWarning"])
        self.assertFalse(host.validate())
        host.request_save()
        self.assertEqual(saves, [])
        self.assertTrue(host.frequency_import_error is not None or not host.validate())

    def test_non_uniform_loaded_frequencies_are_rejected_without_rewriting(self):
        config = fully_valid_gui_config()
        config["test_frequencies"] = [1.0, 2.0, 4.0]
        host = self.make_host(config)

        self.assertTrue(host.frequency_import_error)
        self.assertEqual(
            host.build_config()["test_frequencies"], [1.0, 2.0, 4.0]
        )
        self.assertFalse(host.validate())
        self.assertTrue(host.session.previews["frequencyWarning"])

    def test_frequency_sweep_controls_generate_the_saved_list(self):
        host = self.make_host(fully_valid_gui_config())
        host.session.edit("freq_start", "2.0")
        host.session.edit("freq_stop", "2.4")
        host.session.edit("freq_step", "0.2")
        host.session.edit("freq_extra", "2.6, 3.0")

        self.assertTrue(host.validate())
        built = host.build_config()
        self.assertEqual(
            built["test_frequencies"], [2.0, 2.2, 2.4, 2.6, 3.0]
        )
        self.assertIn("5", host.session.previews["frequencySummary"])

    def test_apply_config_rejects_invalid_payload_and_normalizes_bad_types(self):
        host = self.make_host()
        for payload in (None, ["not", "a", "mapping"], "text", 3):
            with self.subTest(payload=payload):
                with self.assertRaises(ConfigBackfillError):
                    host.apply_config(payload)

        host.apply_config(
            {
                "test_frequencies": ["invalid"],
                "driver_mode": {"enabled": "false"},
                "dut_config": {"max_input_power": "30"},
            }
        )
        self.assertTrue(host.driver_mode_requested())
        self.assertEqual(host.session.freq_start.value(), 4.0)
        self.assertEqual(host.session.freq_stop.value(), 5.6)
        self.assertEqual(host.session.freq_step.value(), 0.4)
        self.assertEqual(host.session.freq_extra.text(), "5.8")
        self.assertEqual(host.session.max_input_power.value(), 33.5)
        self.assertTrue(host.frequency_import_error)

    def test_apply_config_clears_previous_values_and_restores_defaults(self):
        host = self.make_host(fully_valid_gui_config())
        self.assertEqual(host.session.freq_start.value(), 2.4)
        self.assertEqual(host.power_scan_plan_rows[0].start_power.value(), -10.0)

        host.apply_config({})

        self.assertEqual(host.session.freq_start.value(), 4.0)
        self.assertEqual(host.session.freq_stop.value(), 5.6)
        self.assertEqual(host.session.freq_step.value(), 0.4)
        self.assertEqual(host.session.freq_extra.text(), "5.8")
        row = host.power_scan_plan_rows[0]
        self.assertEqual(row.start_power.value(), -38.0)
        self.assertEqual(row.stop_power.value(), -16.0)
        self.assertEqual(row.step.value(), 1.0)
        self.assertEqual(host.session.compression_combo.currentText(), "5dB")
        self.assertEqual(host.session.attenuator_combo.currentText(), "40dB")
        self.assertTrue(host.driver_mode_requested())

    # ---- 多段扫描计划、非法输入与重建 -------------------------------------

    def test_empty_config_starts_with_one_default_power_scan_plan(self):
        host = self.make_host()
        rows = host.power_scan_plan_rows
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].values(), (-38.0, 1.0, -16.0))
        host.session.scanAction("remove", 0)
        self.assertEqual(len(host.power_scan_plan_rows), 1)

    def test_add_plan_continues_from_previous_stop_and_remove_renumbers(self):
        host = self.make_host()
        host.session.scanAction("add", -1)
        self.assertEqual(host.session.scanCount, 2)
        first, second = host.power_scan_plan_rows
        self.assertEqual(second.values(), (-16.0, 1.0, -16.0))
        host.session.edit("scan_0_stop_power", "-10")
        host.session.scanAction("remove", 1)
        self.assertEqual(host.session.scanCount, 1)
        next_row = host.session.power_scan_plan_rows[0]
        self.assertEqual(next_row.values()[0], -38.0)

    def test_plan_gap_is_shown_and_blocks_saving_request(self):
        host = self.make_host(fully_valid_gui_config())
        saves, finalizes, failures = [], [], []
        host.save_requested.connect(lambda: saves.append(True))
        host.finalize_run_requested.connect(lambda: finalizes.append(True))
        host.validation_failed.connect(failures.append)
        host.session.edit("scan_0_stop_power", "-8")
        host.session.scanAction("add", -1)
        host.session.edit("scan_1_start_power", "-6")
        host.session.edit("scan_1_stop_power", "-4")

        self.assertTrue(host.session.previews["summaryWarning"])
        self.assertIn("空档", host.session.previews["scan"][1])
        self.assertFalse(host.validate())
        host.request_save()
        host.request_finalize_run()
        self.assertEqual(saves, [])
        self.assertEqual(finalizes, [])
        self.assertTrue(any("空档" in message for message in failures))

    def test_plan_overlap_and_invalid_boundary_show_errors(self):
        host = self.make_host(fully_valid_gui_config())
        host.session.scanAction("add", -1)
        host.session.edit("scan_1_start_power", "-9")
        host.session.edit("scan_1_stop_power", "-2")
        self.assertTrue(host.session.previews["summaryWarning"])
        self.assertIn("重叠", host.session.previews["scan"][1])
        self.assertFalse(host.validate())

        host.session.edit("scan_1_start_power", "10")
        host.session.edit("scan_1_stop_power", "-2")
        self.assertIn("起始功率不能大于终止功率", host.session.previews["scan"][1])
        self.assertFalse(host.validate())

    def test_multi_plan_config_round_trips_through_save_and_reopen(self):
        host = self.make_host(
            {
                "dut_config": {"max_input_power": 30},
                "signal_source": {
                    "power_scan_plans": [
                        {"start_power": -20.0, "step": 2.0, "stop_power": -14.0},
                        {"start_power": -14.0, "step": 1.0, "stop_power": -11.0},
                    ]
                },
                "driver_mode": {"enabled": False},
            }
        )
        plans = host.build_config()["signal_source"]["power_scan_plans"]
        self.assertEqual(
            plans,
            [
                {"start_power": -20.0, "step": 2.0, "stop_power": -14.0},
                {"start_power": -14.0, "step": 1.0, "stop_power": -11.0},
            ],
        )

        reopened = self.make_host(host.build_config())
        self.assertEqual(
            [row.values() for row in reopened.power_scan_plan_rows],
            [(-20.0, 2.0, -14.0), (-14.0, 1.0, -11.0)],
        )
        self.assertEqual(reopened.build_config()["signal_source"]["power_scan_plans"], plans)

    def test_old_scalar_config_backfills_one_row_and_saves_as_plans(self):
        host = self.make_host(
            {
                "signal_source": {
                    "start_power": -30.0,
                    "step": 0.5,
                    "stop_power": -3.0,
                },
                "driver_mode": {"enabled": False},
            }
        )
        self.assertEqual(len(host.power_scan_plan_rows), 1)
        self.assertEqual(host.power_scan_plan_rows[0].values(), (-30.0, 0.5, -3.0))
        saved = host.build_config()["signal_source"]
        self.assertEqual(
            saved["power_scan_plans"],
            [{"start_power": -30.0, "step": 0.5, "stop_power": -3.0}],
        )

    def test_unreadable_plan_stays_an_import_error_until_rebuild(self):
        host = self.make_host(
            {
                "test_frequencies": [1.0],
                "signal_source": {
                    "power_scan_plans": [
                        {"start_power": -38.0, "step": 1.0, "stop_power": -10.0},
                        {"start_power": "bad", "step": 0.5, "stop_power": -2.0},
                    ]
                },
            }
        )
        self.assertIn("第 2 段", host.power_scan_import_error)
        self.assertEqual(
            [row.values() for row in host.power_scan_plan_rows],
            [(-38.0, 1.0, -10.0)],
        )
        self.assertTrue(host.session.previews["rebuild"])
        self.assertIn("无法完整读取", host.session.previews["scanSummary"])
        self.assertFalse(host.validate())

        host.session.edit("scan_0_start_power", "-37")
        host.session.scanAction("add", -1)
        self.assertIn("第 2 段", host.power_scan_import_error)
        host.session.scanAction("rebuild", -1)
        self.assertIsNone(host.power_scan_import_error)
        self.assertFalse(host.session.previews["rebuild"])
        self.assertNotIn("无法完整读取", host.session.previews["scanSummary"])

    def test_multi_plan_backfill_then_empty_restores_one_default_plan(self):
        host = self.make_host()
        host.apply_config(
            {
                "signal_source": {
                    "power_scan_plans": [
                        {"start_power": -20.0, "step": 2.0, "stop_power": -14.0},
                        {"start_power": -14.0, "step": 1.0, "stop_power": -11.0},
                    ]
                }
            }
        )
        self.assertEqual(host.session.scanCount, 2)
        host.apply_config({})
        self.assertEqual(host.session.scanCount, 1)
        self.assertEqual(host.power_scan_plan_rows[0].values(), (-38.0, 1.0, -16.0))

    def test_raising_dut_limit_refreshes_qml_preview(self):
        host = self.make_host(
            {
                "dut_config": {"max_input_power": 10},
                "signal_source": {"power_scan_plans": [{"start_power": 0, "step": 5, "stop_power": 20}]},
                "driver_mode": {"enabled": False},
            }
        )
        self.assertIn("scan_0_stop_power", host.input_errors())
        host.session.edit("scan_0_stop_power", "30")
        self.assertIn("scan_0_stop_power", host.input_errors())

        host.session.edit("max_input_power", "35")
        self.assertEqual(host.input_errors(), {})
        self.assertTrue(host.session.previews["scanWarning"], [False])
        self.assertIn("7 个目标点", host.session.previews["scanSummary"])
        self.assertEqual(
            host.build_config()["signal_source"]["power_scan_plans"],
            [{"start_power": 0, "step": 5, "stop_power": 30}],
        )

    def test_plan_row_edits_drive_dirty_and_mark_clean(self):
        host = self.make_host(fully_valid_gui_config())
        self.assertTrue(host.validate())
        self.assertFalse(host.is_dirty())
        host.session.edit("freq_start", "2.5")
        self.assertTrue(host.is_dirty())
        self.assertFalse(host.validate())  # endpoint no longer on the step grid
        host.session.edit("freq_start", "2.4")
        self.assertFalse(host.is_dirty())
        host.mark_clean()
        self.assertFalse(host.is_dirty())
        self.assertFalse(host.view_model.dirty)

    # ---- 设备绑定与视图模型 -----------------------------------------------

    def test_apply_device_selection_writes_bindings_into_view_model(self):
        host = self.make_host()
        assignment = {
            "role": "power_supply",
            "supply_id": "DP8B1519",
            "label": "DP8B1519",
            "address": "TCPIP0::192.168.1.102::inst0::INSTR",
            "vendor": "RIGOL TECHNOLOGIES",
            "model": "DP832A",
            "full_code": "DP8B214901519",
            "device_key": "rigol technologies:dp8b214901519",
            "ip": "192.168.1.102",
            "port": 5555,
            "known": True,
        }
        messages, finishes = [], []
        host.discovery_message.connect(messages.append)
        host.device_selection_finished.connect(lambda _r, message: finishes.append(message))

        result = apply_devices(host, [assignment])

        self.assertTrue(result.ok)
        self.assertEqual(
            host.view_model.state.bindings_snapshot(), host.device_bindings
        )
        self.assertEqual(list(host.device_bindings["power_supplies"]), ["DP8B1519"])
        self.assertTrue(any("DP8B1519" in message for message in messages))
        self.assertTrue(finishes)

    def test_rejected_device_selection_leaves_view_model_unchanged(self):
        host = self.make_host()
        failures = []
        host.validation_failed.connect(failures.append)
        before = host.view_model.state

        result = apply_devices(host, [])

        self.assertFalse(result.ok)
        self.assertEqual(
            host.view_model.state.bindings_snapshot(), before.bindings_snapshot()
        )
        self.assertTrue(failures)
        self.assertEqual(host.binding_problems, [])

    def test_invalid_binding_problems_are_reported_on_load_and_validation(self):
        config = {
            "test_frequencies": [1.0],
            "device_bindings": {
                "power_supplies": {
                    "BAD SUPPLY": {
                        "device_key": "rigol technologies:bad",
                        "visa_address": "sim::bad",
                    }
                }
            },
        }
        host = self.make_host(config)
        messages = []
        host.discovery_message.connect(messages.append)
        host.apply_config(config)

        self.assertTrue(host.binding_problems)
        self.assertIn("设备绑定不可用", "".join(messages))
        failures = []
        host.validation_failed.connect(failures.append)
        self.assertFalse(host.validate())
        self.assertIn("设备绑定不可用", failures[-1])

    def test_test_parameters_load_into_view_model_and_backfill_resets_clean(self):
        host = self.make_host(fully_valid_gui_config())
        state = host.view_model.state
        self.assertEqual(
            [frequency.ghz for frequency in state.draft.frequencies], [2.4]
        )
        self.assertFalse(state.dirty)

        host.session.edit("freq_stop", "3.2")
        host.session.edit("freq_step", "0.2")
        host.build_config()
        self.assertTrue(host.view_model.dirty)
        self.assertEqual(
            [frequency.ghz for frequency in host.view_model.state.draft.frequencies],
            [2.4, 2.6, 2.8, 3.0, 3.2],
        )

        host.apply_config(fully_valid_gui_config())
        self.assertFalse(host.is_dirty())
        self.assertFalse(host.view_model.dirty)
        self.assertEqual(
            [frequency.ghz for frequency in host.view_model.state.draft.frequencies],
            [2.4],
        )

    def test_run_status_is_rendered_from_the_view_model(self):
        host = self.make_host()
        host.set_run_status("当前运行: run-20261102")
        self.assertEqual(host.state["status"], "当前运行: run-20261102")
        self.assertEqual(host.view_model.state.run_status, "当前运行: run-20261102")

    # ---- 最终化、取消、清理与重连 -----------------------------------------

    def test_finalizing_blocks_repeated_submit_and_restores_state(self):
        host = self.make_host(fully_valid_gui_config())
        finalizes = []
        host.finalize_run_requested.connect(lambda: finalizes.append(True))
        host.set_finalizing(True)
        state = host.state
        self.assertFalse(state["editable"])
        self.assertFalse(state["finalize"])
        self.assertFalse(state["back"])
        self.assertTrue(state["connecting"])
        host.request_finalize_run()
        self.assertEqual(finalizes, [])

        host.set_connection_cancelling()
        self.assertTrue(host.state["cancelling"])
        self.assertEqual(host.state["status"], "正在取消连接…")

        host.set_finalizing(False)
        state = host.state
        self.assertTrue(state["editable"])
        self.assertTrue(state["finalize"])
        self.assertTrue(state["back"])
        self.assertFalse(state["cancelling"])

    def test_reconnect_mode_only_changes_final_button_semantics(self):
        host = self.make_host(fully_valid_gui_config())
        default = host.state
        self.assertEqual(default["finalizeText"], "连接仪器")
        self.assertEqual(default["finalizeTip"], "校验并保存当前配置，释放旧端口并冻结执行上下文，然后检查全部仪器；连接成功后才进入测量，失败会留在本页")

        host.set_reconnect_required(True)
        reconnect = host.state
        self.assertEqual(reconnect["finalizeText"], "重新连接仪器")
        self.assertEqual(reconnect["finalizeTip"], "使用当前执行上下文的冻结硬件快照重新连接仪器")

        host.set_reconnect_required(False)
        self.assertEqual(host.state["finalizeText"], "连接仪器")

    def test_cleanup_and_recovery_state_route_qml_actions(self):
        host = self.make_host(fully_valid_gui_config())
        retries, recovers = [], []
        host.retry_cleanup_requested.connect(lambda: retries.append(True))
        host.recover_connection_requested.connect(lambda: recovers.append(True))

        host.set_cleanup_required(True)
        state = host.state
        self.assertTrue(state["cleanupRequired"])
        self.assertFalse(state["finalize"])
        host.session.request("retryCleanup")
        host.session.request("recoverConnection")
        self.assertEqual(retries, [True])
        self.assertEqual(recovers, [True])

        host.set_connection_recovering(True)
        state = host.state
        self.assertTrue(state["recovering"])
        self.assertTrue(state["connecting"])
        self.assertFalse(state["back"])
        self.assertEqual(state["status"], "正在恢复仪器连接并清理…")

        host.set_connection_recovering(False)
        host.set_cleanup_required(False)
        self.assertTrue(host.state["finalize"])

    def test_save_and_finalize_requests_emit_only_after_validation(self):
        host = self.make_host(fully_valid_gui_config())
        saves, finalizes = [], []
        host.save_requested.connect(lambda: saves.append(True))
        host.finalize_run_requested.connect(lambda: finalizes.append(True))

        host.request_save()
        host.request_finalize_run()

        self.assertEqual(saves, [True])
        self.assertEqual(finalizes, [True])

    def test_qml_buttons_trigger_host_signals(self):
        host = self.make_host(fully_valid_gui_config())
        quick = self.quick_host(host)
        backs, saves, finalizes = [], [], []
        host.power_step_requested.connect(lambda: backs.append(True))
        host.save_requested.connect(lambda: saves.append(True))
        host.finalize_run_requested.connect(lambda: finalizes.append(True))
        from tests.support.quick_controls import click_quick_control

        click_quick_control(quick, "configurationBack")
        click_quick_control(quick, "configurationSave")
        click_quick_control(quick, "configurationFinalize")
        self.assertEqual(backs, [True])
        self.assertEqual(saves, [True])
        self.assertEqual(finalizes, [True])

    def test_capture_and_restore_edit_state_rolls_back_dirty_fields(self):
        host = self.make_host(fully_valid_gui_config())
        host.session.edit("freq_stop", "3.2")
        snapshot = host.capture_edit_state()
        fields_before = copy.deepcopy(host.session.fields)
        host.session.edit("freq_start", "not-a-number")
        self.assertTrue(host.input_errors())
        self.assertTrue(host.is_dirty())

        host.restore_edit_state(snapshot)

        self.assertEqual(host.session.fields, fields_before)
        self.assertEqual(host.input_errors(), {})
        self.assertTrue(host.is_dirty())


if __name__ == "__main__":
    unittest.main()
