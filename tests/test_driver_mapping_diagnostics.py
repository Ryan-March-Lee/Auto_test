"""E2：驱动映射失败诊断快照的纯构造契约。

快照模块只把一次搜索失败的现场整理成文档并发放副本。这里不打开仪器、不读配置、
不写文件，因此可以直接锁定字段集合、探测顺序、``used`` 标记与防御性复制语义；落盘
路径和“写盘失败不覆盖主异常”仍由 ``DriverPowerMappingUseCase`` 的定向测试覆盖。
"""

import copy
import unittest
from unittest.mock import Mock, patch

from application.measurements.driver_mapping_diagnostics import (
    DriverMappingDiagnosticContext,
    build_failure_snapshot,
    copy_failure_snapshot,
)
from application.measurements.driver_mapping_search import DriverMappingProbe
from application.measurements.driver_mapping_service import DriverMappingError
from domain.measurement.values import PowerDbm

# 迁移前后一致的字段集合与顺序：追加的 ``stage_error`` / ``cleanup`` 由落盘方补上。
SNAPSHOT_FIELDS = (
    "measurement_type",
    "run_id",
    "frequency_ghz",
    "target_dbm",
    "source_power_min_dbm",
    "source_power_max_dbm",
    "driver_gain_estimate_db",
    "attenuator_db",
    "candidate_source_powers_dbm",
    "probes",
    "error",
)


def _context(target_dbm=-20.0):
    return DriverMappingDiagnosticContext(
        measurement_type="driver_power_mapping",
        run_id="run-diagnostics",
        frequency_ghz=1.5,
        target_dbm=target_dbm,
        source_power_min_dbm=-100.0,
        source_power_max_dbm=10.0,
        driver_gain_estimate_db=30.0,
        attenuator_db=10.0,
    )


def _probe(source, output, *, raw=-45.0, used=False):
    return DriverMappingProbe(
        PowerDbm(source), PowerDbm(raw), PowerDbm(output), used=used
    )


class SnapshotConstructionTests(unittest.TestCase):
    def test_snapshot_keeps_the_documented_fields_in_order(self):
        snapshot = build_failure_snapshot(
            _context(),
            probes=[_probe(-40.0, -11.0)],
            candidates=[-39.5, -39.75],
            reason="无有效进展",
        )

        self.assertEqual(tuple(snapshot), SNAPSHOT_FIELDS)
        self.assertEqual(snapshot["measurement_type"], "driver_power_mapping")
        self.assertEqual(snapshot["run_id"], "run-diagnostics")
        self.assertEqual(snapshot["frequency_ghz"], 1.5)
        self.assertEqual(snapshot["target_dbm"], -20.0)
        self.assertEqual(snapshot["source_power_min_dbm"], -100.0)
        self.assertEqual(snapshot["source_power_max_dbm"], 10.0)
        self.assertEqual(snapshot["driver_gain_estimate_db"], 30.0)
        self.assertEqual(snapshot["attenuator_db"], 10.0)
        self.assertEqual(snapshot["error"], "无有效进展")

    def test_probe_rows_follow_measurement_order_with_one_based_indexes(self):
        probes = [
            _probe(-40.0, -11.0, raw=-45.0),
            _probe(-39.5, -10.4, raw=-44.5),
            _probe(-39.0, -9.8, raw=-44.0),
        ]
        snapshot = build_failure_snapshot(
            _context(), probes=probes, candidates=[], reason="失败"
        )

        rows = snapshot["probes"]
        self.assertEqual([row["probe_index"] for row in rows], [1, 2, 3])
        self.assertEqual([row["source_set_dbm"] for row in rows], [-40.0, -39.5, -39.0])
        self.assertEqual([row["analyzer_raw_dbm"] for row in rows], [-45.0, -44.5, -44.0])
        self.assertEqual(
            [row["driver_output_dbm"] for row in rows], [-11.0, -10.4, -9.8]
        )
        for row in rows:
            self.assertAlmostEqual(
                row["gain_db"], row["driver_output_dbm"] - row["source_set_dbm"]
            )

    def test_used_markers_reflect_hit_allocation_without_being_cleared(self):
        probes = [
            _probe(-40.0, -20.5, used=True),
            _probe(-39.5, -19.9),
            _probe(-39.0, -17.0, used=True),
        ]
        snapshot = build_failure_snapshot(
            _context(), probes=probes, candidates=[-38.5], reason="失败"
        )

        self.assertEqual(
            [row["used"] for row in snapshot["probes"]], [True, False, True]
        )

    def test_measurement_limit_failure_records_no_candidates(self):
        # 达到单目标测量上限时纯搜索不保留候选，只保留完整探测轨迹。
        snapshot = build_failure_snapshot(
            _context(-19.0),
            probes=[_probe(-40.0, -20.0), _probe(-38.0, -19.5)],
            candidates=[],
            reason="达到测量上限",
        )

        self.assertEqual(snapshot["candidate_source_powers_dbm"], [])
        self.assertEqual(len(snapshot["probes"]), 2)

    def test_candidates_and_probe_rows_are_never_shared_with_the_search_state(self):
        candidates = [-39.5, -39.75]
        probes = [_probe(-40.0, -11.0)]
        snapshot = build_failure_snapshot(
            _context(), probes=probes, candidates=candidates, reason="失败"
        )

        candidates.append(999.0)
        probes.append(_probe(-38.0, -9.0))
        probes[0].used = True

        self.assertEqual(snapshot["candidate_source_powers_dbm"], [-39.5, -39.75])
        self.assertEqual(len(snapshot["probes"]), 1)
        self.assertFalse(snapshot["probes"][0]["used"])
        self.assertEqual(snapshot["probes"][0]["source_set_dbm"], -40.0)


class SnapshotCopyTests(unittest.TestCase):
    def test_copy_detaches_every_nested_row_and_list(self):
        snapshot = build_failure_snapshot(
            _context(),
            probes=[_probe(-40.0, -11.0, used=True)],
            candidates=[-39.5],
            reason="失败",
        )
        copied = copy_failure_snapshot(snapshot)

        copied["probes"][0]["used"] = False
        copied["candidate_source_powers_dbm"].append(1234.0)
        copied["stage_error"] = "调用方补写"

        self.assertTrue(snapshot["probes"][0]["used"])
        self.assertEqual(snapshot["candidate_source_powers_dbm"], [-39.5])
        self.assertNotIn("stage_error", snapshot)
        self.assertEqual(copied["probes"][0]["probe_index"], 1)

    def test_second_copy_does_not_see_mutations_of_the_first(self):
        snapshot = build_failure_snapshot(
            _context(), probes=[_probe(-40.0, -11.0)], candidates=[], reason="失败"
        )

        first = copy_failure_snapshot(snapshot)
        first["probes"][0]["driver_output_dbm"] = 100.0
        second = copy_failure_snapshot(snapshot)

        self.assertEqual(second["probes"][0]["driver_output_dbm"], -11.0)


class ServiceSnapshotOwnershipTests(unittest.TestCase):
    def test_service_publishes_a_defensive_copy_and_none_before_failure(self):
        from tests.test_driver_mapping_service import _config, _service

        service = _service(
            lambda _source: 0.0,
            config=_config(start=-100.0, gain=1.0),
        )
        self.assertIsNone(service.diagnostic_failure_payload())

        with self.assertRaisesRegex(DriverMappingError, "下界"):
            service.run()

        snapshot = service.diagnostic_failure_payload()
        self.assertIsNotNone(snapshot)
        expected = copy.deepcopy(snapshot)
        snapshot["probes"][0]["used"] = not snapshot["probes"][0]["used"]
        snapshot["candidate_source_powers_dbm"].append(1234.0)
        snapshot["stage_error"] = "调用方补写"

        self.assertEqual(service.diagnostic_failure_payload(), expected)

    def test_new_run_clears_a_previous_failure_snapshot(self):
        from tests.test_driver_mapping_service import _config, _service

        service = _service(lambda _source: 0.0, config=_config(start=-100.0, gain=1.0))
        with self.assertRaisesRegex(DriverMappingError, "下界"):
            service.run()
        self.assertIsNotNone(service.diagnostic_failure_payload())

        service.inst_ctrl.setup_driver_amplifier_power = Mock(
            side_effect=OSError("second run cannot start")
        )
        with self.assertRaisesRegex(OSError, "second run"):
            service.run()

        # 第二次执行在构建阶段失败，没有搜索现场；不能把上一轮的探测轨迹当成
        # 当前失败保存。
        self.assertIsNone(service.diagnostic_failure_payload())

    def test_service_snapshot_matches_the_attempt_limit_probes(self):
        from tests.test_driver_mapping_service import _service

        service = _service(lambda source: source + 0.5)
        with patch(
            "application.measurements.driver_mapping_service.DRIVER_MAPPING_MAX_ATTEMPTS_PER_TARGET",
            1,
        ):
            with self.assertRaisesRegex(DriverMappingError, "1 次测量内"):
                service.run()

        snapshot = service.diagnostic_failure_payload()
        self.assertIsNotNone(snapshot)
        # 起点一次 + 目标搜索一次；测量上限失败不带候选。
        self.assertEqual(len(snapshot["probes"]), 2)
        self.assertEqual(snapshot["candidate_source_powers_dbm"], [])
        self.assertEqual(snapshot["probes"][0]["probe_index"], 1)
        self.assertEqual(snapshot["probes"][1]["probe_index"], 2)
        self.assertIn("1 次测量内", snapshot["error"])


if __name__ == "__main__":
    unittest.main()
