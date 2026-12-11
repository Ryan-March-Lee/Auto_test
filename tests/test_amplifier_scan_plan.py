"""主功放扫描计划的纯计算与源功率范围预检。

本文件只验证计划入口本身：不创建服务、不启动 Qt、不连接仪器。计划必须在任何仪器
动作之前给出整组可下发的扫描点，越界失败与 epsilon 收敛语义与历史服务保持一致。
"""

import unittest
from dataclasses import replace

from application.dto import AmplifierInputError, DriverMappingTargetPoint
from application.measurements import driver_mapping_search
from application.measurements.amplifier_scan_plan import (
    SIGNAL_SOURCE_POWER_MAX_DBM,
    SIGNAL_SOURCE_POWER_MIN_DBM,
    AmplifierScanPoint,
    plan_amplifier_run_points,
    plan_amplifier_scan_points,
    require_source_power_in_range,
)
from domain.measurement.values import CableLossTable, Frequency, PowerDbm
from tests.contract_doubles import amplifier_inputs


def _loss_table(mapping):
    return CableLossTable.from_mapping(mapping, source="测试线损")


def _no_driver_inputs(*, plans=((-3.0, 1.0, -1.0),), frequencies=(1.0,)):
    inputs = amplifier_inputs(
        power_scan_plans=plans,
        max_input_power_dbm=1000.0,
    )
    return replace(
        inputs,
        frequencies=tuple(Frequency.from_ghz(item) for item in frequencies),
    )


def _single_point_inputs(power_dbm, *, frequencies=(1.0,)):
    inputs = amplifier_inputs(
        start_power_dbm=power_dbm,
        stop_power_dbm=power_dbm,
        max_input_power_dbm=1000.0,
    )
    return replace(
        inputs,
        frequencies=tuple(Frequency.from_ghz(item) for item in frequencies),
    )


def _driver_inputs(*, frequencies=(1.0,)):
    inputs = amplifier_inputs(
        driver_enabled=True,
        power_scan_plans=((-10.0, 1.0, -8.0),),
    )
    return replace(
        inputs,
        frequencies=tuple(Frequency.from_ghz(item) for item in frequencies),
    )


def _targets(frequency_ghz, values):
    return tuple(
        DriverMappingTargetPoint(
            frequency_ghz=frequency_ghz,
            target_input_power_dbm=target,
            source_power_dbm=target - 10.0,
            driver_output_power_dbm=target + 1.0,
        )
        for target in values
    )


def _target_with_source(frequency_ghz, target, source):
    return DriverMappingTargetPoint(
        frequency_ghz=frequency_ghz,
        target_input_power_dbm=target,
        source_power_dbm=source,
        driver_output_power_dbm=target + 1.0,
    )


class NoDriverScanPlanTests(unittest.TestCase):
    """无驱动模式：目标 DUT 输入按线①反算源功率，整组点先预检。"""

    def test_source_power_is_reverse_calculated_from_cable_one(self):
        inputs = _no_driver_inputs()
        table = _loss_table({"1.0": {"cable1": 2.0}})

        points = plan_amplifier_scan_points(
            inputs,
            Frequency.from_ghz(1.0),
            loss_table=table,
            driver_targets={},
        )

        self.assertEqual(
            [
                (point.target_input_power.dbm, point.source_power.dbm)
                for point in points
            ],
            [(-3.0, -1.0), (-2.0, 0.0), (-1.0, 1.0)],
        )
        self.assertTrue(all(point.driver_output_power is None for point in points))

    def test_each_frequency_uses_its_own_cable_one(self):
        inputs = _no_driver_inputs(
            plans=((-3.0, 1.0, -2.0),), frequencies=(1.0, 2.0)
        )
        table = _loss_table({"1.0": {"cable1": 1.0}, "2.0": {"cable1": 4.0}})

        first = plan_amplifier_scan_points(
            inputs,
            Frequency.from_ghz(1.0),
            loss_table=table,
            driver_targets={},
        )
        second = plan_amplifier_scan_points(
            inputs,
            Frequency.from_ghz(2.0),
            loss_table=table,
            driver_targets={},
        )

        self.assertEqual([point.source_power.dbm for point in first], [-2.0, -1.0])
        self.assertEqual([point.source_power.dbm for point in second], [1.0, 2.0])
        self.assertEqual(
            [point.target_input_power.dbm for point in first], [-3.0, -2.0]
        )
        self.assertEqual(
            [point.target_input_power.dbm for point in second], [-3.0, -2.0]
        )

    def test_out_of_range_target_fails_the_whole_plan(self):
        inputs = _single_point_inputs(19.0)
        table = _loss_table({"1.0": {"cable1": 2.0}})

        with self.assertRaisesRegex(AmplifierInputError, "超出可设范围"):
            plan_amplifier_scan_points(
                inputs,
                Frequency.from_ghz(1.0),
                loss_table=table,
                driver_targets={},
            )

    def test_boundary_point_is_accepted_and_clamped(self):
        inputs = _single_point_inputs(19.0)
        table = _loss_table({"1.0": {"cable1": 1.0}})

        points = plan_amplifier_scan_points(
            inputs,
            Frequency.from_ghz(1.0),
            loss_table=table,
            driver_targets={},
        )

        self.assertEqual(len(points), 1)
        self.assertEqual(points[0].target_input_power.dbm, 19.0)
        self.assertEqual(points[0].source_power.dbm, 20.0)

    def test_epsilon_level_boundary_error_is_clamped_to_the_boundary(self):
        inputs = _single_point_inputs(19.0)
        table = _loss_table({"1.0": {"cable1": 1.0 + 1e-10}})

        points = plan_amplifier_scan_points(
            inputs,
            Frequency.from_ghz(1.0),
            loss_table=table,
            driver_targets={},
        )

        self.assertEqual(points[0].source_power.dbm, SIGNAL_SOURCE_POWER_MAX_DBM)
        self.assertNotEqual(points[0].source_power.dbm, 20.0000000001)

    def test_boundary_error_beyond_epsilon_is_still_rejected(self):
        inputs = _single_point_inputs(19.0)
        table = _loss_table({"1.0": {"cable1": 1.0 + 1e-7}})

        with self.assertRaisesRegex(AmplifierInputError, "超出可设范围"):
            plan_amplifier_scan_points(
                inputs,
                Frequency.from_ghz(1.0),
                loss_table=table,
                driver_targets={},
            )


class DriverScanPlanTests(unittest.TestCase):
    """驱动模式：只消费构造期已校验的目标表，不重新计算或排序。"""

    def test_uses_prevalidated_targets_in_original_order(self):
        inputs = _driver_inputs()
        grouped = {Frequency.from_ghz(1.0): _targets("1.0", [-10.0, -9.0, -8.0])}

        points = plan_amplifier_scan_points(
            inputs,
            Frequency.from_ghz(1.0),
            loss_table=_loss_table({"1.0": {"cable1": 1.0}}),
            driver_targets=grouped,
        )

        self.assertEqual(points[0].target_input_power.dbm, -10.0)
        self.assertEqual(points[0].source_power.dbm, -20.0)
        self.assertEqual(points[0].driver_output_power.dbm, -9.0)
        self.assertEqual(
            [point.target_input_power.dbm for point in points],
            [-10.0, -9.0, -8.0],
        )
        self.assertEqual(
            [point.driver_output_power.dbm for point in points],
            [-9.0, -8.0, -7.0],
        )

    def test_missing_frequency_is_rejected(self):
        inputs = _driver_inputs()

        with self.assertRaisesRegex(AmplifierInputError, "缺少测试频率"):
            plan_amplifier_scan_points(
                inputs,
                Frequency.from_ghz(1.0),
                loss_table=_loss_table({"1.0": {"cable1": 1.0}}),
                driver_targets={},
            )

    def test_driver_mode_does_not_require_cable_one(self):
        # 驱动模式的 DUT 输入来自目标表，线①只用于无驱动反算；线损表缺少线①时
        # 计划仍可用（该校验由校准输入与目标网格在构造阶段负责）。
        inputs = _driver_inputs()
        grouped = {Frequency.from_ghz(1.0): _targets("1.0", [-10.0])}

        points = plan_amplifier_scan_points(
            inputs,
            Frequency.from_ghz(1.0),
            loss_table=_loss_table({"1.0": {"cable2": 1.0}}),
            driver_targets=grouped,
        )

        self.assertEqual(points[0].driver_output_power.dbm, -9.0)


class DriverSourceRangeTests(unittest.TestCase):
    """驱动映射导入的目标表也必须落在信号源硬件可设范围。"""

    def test_source_above_the_hardware_limit_is_rejected(self):
        inputs = _driver_inputs()
        grouped = {
            Frequency.from_ghz(1.0): (
                _target_with_source(
                    "1.0", -10.0, SIGNAL_SOURCE_POWER_MAX_DBM + 1.0
                ),
            )
        }

        with self.assertRaisesRegex(AmplifierInputError, "驱动映射目标表给出的信号源"):
            plan_amplifier_scan_points(
                inputs,
                Frequency.from_ghz(1.0),
                loss_table=_loss_table({"1.0": {"cable1": 1.0}}),
                driver_targets=grouped,
            )

    def test_source_at_the_epsilon_boundary_is_clamped(self):
        inputs = _driver_inputs()
        grouped = {
            Frequency.from_ghz(1.0): (
                _target_with_source(
                    "1.0", -10.0, SIGNAL_SOURCE_POWER_MAX_DBM + 5e-10
                ),
            )
        }

        points = plan_amplifier_scan_points(
            inputs,
            Frequency.from_ghz(1.0),
            loss_table=_loss_table({"1.0": {"cable1": 1.0}}),
            driver_targets=grouped,
        )

        self.assertEqual(points[0].source_power.dbm, SIGNAL_SOURCE_POWER_MAX_DBM)

    def test_run_plan_rejects_one_bad_frequency_before_any_scan(self):
        inputs = _driver_inputs(frequencies=(1.0, 2.0))
        grouped = {
            Frequency.from_ghz(1.0): _targets("1.0", [-10.0]),
            Frequency.from_ghz(2.0): (
                _target_with_source(
                    "2.0", -10.0, SIGNAL_SOURCE_POWER_MAX_DBM + 2.0
                ),
            ),
        }

        with self.assertRaisesRegex(AmplifierInputError, "2 GHz"):
            plan_amplifier_run_points(
                inputs,
                loss_table=_loss_table({"1.0": {"cable1": 1.0}}),
                driver_targets=grouped,
            )

    def test_run_plan_returns_every_frequency(self):
        inputs = _driver_inputs(frequencies=(1.0, 2.0))
        grouped = {
            Frequency.from_ghz(1.0): _targets("1.0", [-10.0]),
            Frequency.from_ghz(2.0): _targets("2.0", [-10.0]),
        }

        plans = plan_amplifier_run_points(
            inputs,
            loss_table=_loss_table({"1.0": {"cable1": 1.0}}),
            driver_targets=grouped,
        )

        self.assertEqual(
            sorted(frequency.ghz for frequency in plans), [1.0, 2.0]
        )


class SourcePowerRangeTests(unittest.TestCase):
    """范围预检本身：任意一点越界都拒绝整组，epsilon 只收敛误差。"""

    def test_any_out_of_range_point_rejects_the_whole_group(self):
        points = (
            (PowerDbm(-10.0), PowerDbm(-9.5)),
            (PowerDbm(-10.0), PowerDbm(SIGNAL_SOURCE_POWER_MAX_DBM + 1e-7)),
        )

        with self.assertRaisesRegex(AmplifierInputError, "超出可设范围"):
            require_source_power_in_range(Frequency.from_ghz(1.0), points)

    def test_exact_bounds_are_accepted(self):
        points = (
            (PowerDbm(-10.0), PowerDbm(SIGNAL_SOURCE_POWER_MIN_DBM)),
            (PowerDbm(-10.0), PowerDbm(SIGNAL_SOURCE_POWER_MAX_DBM)),
        )

        normalized = require_source_power_in_range(Frequency.from_ghz(1.0), points)

        self.assertEqual([source.dbm for _, source in normalized], [-100.0, 20.0])

    def test_epsilon_boundary_error_is_clamped(self):
        points = (
            (PowerDbm(-10.0), PowerDbm(SIGNAL_SOURCE_POWER_MAX_DBM + 5e-10)),
            (PowerDbm(-10.0), PowerDbm(SIGNAL_SOURCE_POWER_MIN_DBM - 5e-10)),
        )

        normalized = require_source_power_in_range(Frequency.from_ghz(1.0), points)

        self.assertEqual([source.dbm for _, source in normalized], [20.0, -100.0])

    def test_beyond_epsilon_is_rejected(self):
        points = ((PowerDbm(-10.0), PowerDbm(SIGNAL_SOURCE_POWER_MIN_DBM - 1e-7)),)

        with self.assertRaisesRegex(AmplifierInputError, "超出可设范围"):
            require_source_power_in_range(Frequency.from_ghz(1.0), points)

    def test_empty_group_is_allowed(self):
        self.assertEqual(
            require_source_power_in_range(Frequency.from_ghz(1.0), ()), ()
        )


class ScanPlanContractTests(unittest.TestCase):
    """计划边界与单一定义契约。"""

    def test_scan_point_keeps_the_service_unpacking_order(self):
        point = AmplifierScanPoint(PowerDbm(-3.0), PowerDbm(-1.0), None)

        target, source, driver_output = point

        self.assertEqual((target.dbm, source.dbm, driver_output), (-3.0, -1.0, None))
        self.assertEqual(point, (PowerDbm(-3.0), PowerDbm(-1.0), None))

    def test_search_range_constants_come_from_the_single_definition(self):
        self.assertIs(
            driver_mapping_search.SIGNAL_SOURCE_POWER_MIN_DBM,
            SIGNAL_SOURCE_POWER_MIN_DBM,
        )
        self.assertIs(
            driver_mapping_search.SIGNAL_SOURCE_POWER_MAX_DBM,
            SIGNAL_SOURCE_POWER_MAX_DBM,
        )
        self.assertIs(
            driver_mapping_search.DRIVER_MAPPING_SOURCE_MIN_DBM,
            SIGNAL_SOURCE_POWER_MIN_DBM,
        )
        self.assertIs(
            driver_mapping_search.DRIVER_MAPPING_SOURCE_MAX_DBM,
            SIGNAL_SOURCE_POWER_MAX_DBM,
        )

    def test_non_input_object_is_rejected(self):
        with self.assertRaises(TypeError):
            plan_amplifier_scan_points(
                object(),
                Frequency.from_ghz(1.0),
                loss_table=_loss_table({"1.0": {"cable1": 0.0}}),
                driver_targets={},
            )

    def test_non_loss_table_is_rejected(self):
        with self.assertRaises(TypeError):
            plan_amplifier_scan_points(
                _driver_inputs(),
                Frequency.from_ghz(1.0),
                loss_table={"1.0": {"cable1": 0.0}},
                driver_targets={},
            )


if __name__ == "__main__":
    unittest.main()
