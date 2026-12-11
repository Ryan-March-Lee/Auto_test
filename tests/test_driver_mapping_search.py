"""E1：驱动映射搜索算法的纯决策测试。

覆盖从服务迁出的 bracket、斜率、最大间隙、独立命中与源功率决策逻辑。这里不
创建仪器、不读取配置、不发布事件：所有输入都是已经测得的探测轨迹，因此可以直接
锁定搜索语义，而不经过硬件动作或服务清理路径。
"""

import unittest

from application.measurements.driver_mapping_search import (
    DRIVER_MAPPING_HIT_TOLERANCE_DB,
    DriverMappingProbe,
    DriverMappingSearchExhausted,
    bracket,
    find_unused_hit,
    is_measured,
    next_source,
    search_target,
    slope_hint,
    widest_unmeasured_bracket_gap,
)
from domain.measurement.values import PowerDbm


def _probe(source, output, *, raw=-50.0, used=False):
    return DriverMappingProbe(
        PowerDbm(source), PowerDbm(raw), PowerDbm(output), used=used
    )


class BracketAndHitTests(unittest.TestCase):
    def test_bracket_returns_nearest_measured_point_on_each_side(self):
        probes = [
            _probe(-40.0, -21.0),
            _probe(-30.0, -25.0),
            _probe(-20.0, -19.0),
        ]

        lower, upper = bracket(probes, -20.0)

        self.assertEqual(lower.source_power.dbm, -40.0)
        self.assertEqual(upper.source_power.dbm, -20.0)

    def test_equal_output_ties_prefer_the_source_closer_to_the_target(self):
        probes = [
            _probe(-40.0, -21.0),
            _probe(-30.0, -21.0),
            _probe(-10.0, -19.0),
            _probe(-20.0, -19.0),
        ]

        lower, upper = bracket(probes, -20.0)

        self.assertEqual(lower.source_power.dbm, -30.0)
        self.assertEqual(upper.source_power.dbm, -20.0)

    def test_exact_target_output_is_not_a_bracket_but_is_a_hit(self):
        probes = [_probe(-10.0, -20.0)]

        self.assertEqual(bracket(probes, -20.0), (None, None))
        hit = find_unused_hit(probes, -20.0)
        self.assertIs(hit, probes[0])

    def test_is_measured_uses_the_source_power_epsilon(self):
        probes = [_probe(1.0, -10.0)]

        self.assertTrue(is_measured(probes, 1.0 + 0.5e-9))
        self.assertFalse(is_measured(probes, 1.0 + 2e-9))

    def test_find_unused_hit_skips_allocated_readings_and_prefers_the_closest(self):
        allocated = _probe(-40.0, -20.01, used=True)
        closest = _probe(-40.5, -20.05)
        farther = _probe(-41.0, -19.9)
        probes = [allocated, closest, farther]

        self.assertIs(find_unused_hit(probes, -20.0), closest)

        closest.used = True
        self.assertIs(find_unused_hit(probes, -20.0), farther)
        farther.used = True
        self.assertIsNone(find_unused_hit(probes, -20.0))

    def test_hit_tolerance_includes_the_epsilon_boundary(self):
        inside = _probe(
            -10.0, -20.0 + DRIVER_MAPPING_HIT_TOLERANCE_DB
        )
        outside = _probe(
            -10.0, -20.0 + DRIVER_MAPPING_HIT_TOLERANCE_DB + 2e-9
        )

        self.assertIs(find_unused_hit([inside], -20.0), inside)
        self.assertIsNone(find_unused_hit([outside], -20.0))


class SlopeAndGapTests(unittest.TestCase):
    def test_slope_hint_uses_the_latest_positive_measured_segment(self):
        probes = [
            _probe(20.0, 25.0),
            _probe(0.0, 0.0),
            _probe(10.0, 2.0),
        ]

        self.assertAlmostEqual(slope_hint(probes, gain_estimate_db=1.0), 2.3)

    def test_slope_hint_floor_applies_to_very_flat_positive_segments(self):
        probes = [_probe(0.0, 0.0), _probe(10.0, 0.1)]

        self.assertAlmostEqual(slope_hint(probes, gain_estimate_db=1.0), 0.05)

    def test_slope_hint_falls_back_to_the_gain_estimate_without_positive_slope(self):
        probes = [_probe(0.0, 5.0), _probe(10.0, 0.0)]

        self.assertAlmostEqual(slope_hint(probes, gain_estimate_db=3.0), 3.0)
        self.assertAlmostEqual(slope_hint(probes, gain_estimate_db=0.0), 0.05)

    def test_widest_unmeasured_bracket_gap_picks_the_largest_hole(self):
        lower = _probe(-40.0, -21.0)
        upper = _probe(-20.0, -19.0)
        probes = [lower, _probe(-38.0, -35.0), _probe(-30.0, -35.0), upper]

        self.assertEqual(
            widest_unmeasured_bracket_gap(lower, upper, probes), -25.0
        )
        self.assertFalse(is_measured(probes, -25.0))


class NextSourceTests(unittest.TestCase):
    def test_repeated_unbracketed_candidates_advance_to_new_bounded_source_power(self):
        probes = [
            _probe(source, -30.0)
            for source in (-30.0, -20.0, -25.0, -15.0)
        ]

        decision = next_source(
            probes,
            -20.0,
            source_power_max_dbm=20.0,
            gain_estimate_db=1.0,
        )

        self.assertAlmostEqual(decision.source_power, -5.0)
        self.assertLessEqual(decision.source_power, 20.0)
        self.assertFalse(is_measured(probes, decision.source_power))
        self.assertEqual(decision.candidates, (-5.0, -10.0, 0.0))
        self.assertIsNone(decision.fallback)

    def test_repeated_bisection_candidates_fall_back_to_unmeasured_bracket_gap(self):
        probes = [
            _probe(source, output)
            for source, output in (
                (-40.0, -21.0),  # nearest measured output below target
                (-35.0, -35.0),  # first quarter already measured
                (-30.0, -35.0),  # midpoint already measured
                (-25.0, -35.0),  # third quarter already measured
                (-20.0, -19.0),  # nearest measured output above target
            )
        ]

        decision = next_source(
            probes,
            -20.0,
            source_power_max_dbm=20.0,
            gain_estimate_db=1.0,
        )

        self.assertAlmostEqual(decision.source_power, -37.5)
        self.assertEqual(decision.fallback, "bracket_gap")
        self.assertEqual(decision.bracket_source_dbm, (-40.0, -20.0))
        self.assertFalse(is_measured(probes, decision.source_power))

    def test_all_measured_candidates_advance_to_the_next_unmeasured_frontier(self):
        probes = [_probe(0.0, -21.0)]
        probes.extend(_probe(source, -40.0) for source in (0.5, 1.0, 1.5))

        decision = next_source(
            probes,
            -20.0,
            source_power_max_dbm=20.0,
            gain_estimate_db=1.0,
        )

        # 已测轨迹的前沿是 1.5 dBm；沿目标方向最多推进一个最大步长，仍收敛在
        # 信号源硬件上限 20 dBm 以内。
        self.assertAlmostEqual(decision.source_power, 11.5)
        self.assertEqual(decision.fallback, "frontier")
        self.assertIsNone(decision.bracket_source_dbm)
        self.assertFalse(is_measured(probes, decision.source_power))

    def test_exhausted_search_keeps_the_original_candidates_and_reports_no_progress(self):
        probes = [_probe(-100.0, -90.0)]

        with self.assertRaises(DriverMappingSearchExhausted) as caught:
            next_source(
                probes,
                -100.0,
                source_power_max_dbm=20.0,
                gain_estimate_db=1.0,
            )

        self.assertEqual(caught.exception.kind, "no_progress")
        self.assertEqual(caught.exception.candidates, (-110.0, -105.0, -115.0))
        self.assertIsNone(caught.exception.bracket_source_dbm)


class SearchTargetTests(unittest.TestCase):
    def test_measures_through_the_callback_until_the_target_is_hit(self):
        probes = [_probe(-31.0, -21.0)]
        requested = []

        def measure(source_power):
            requested.append(source_power)
            probe = _probe(source_power, source_power + 10.0)
            probes.append(probe)
            return probe

        hit = search_target(
            probes,
            -20.0,
            source_power_max_dbm=20.0,
            gain_estimate_db=1.0,
            max_attempts=5,
            measure=measure,
        )

        self.assertEqual(requested, [-30.0])
        self.assertEqual(hit.output_power.dbm, -20.0)

    def test_callback_that_only_returns_readings_does_not_repeat_the_source(self):
        probes = [_probe(-31.0, -21.0)]
        requested = []

        def measure(source_power):
            requested.append(source_power)
            output = -21.0 if len(requested) == 1 else -20.0
            return _probe(source_power, output)

        hit = search_target(
            probes,
            -20.0,
            source_power_max_dbm=20.0,
            gain_estimate_db=1.0,
            max_attempts=5,
            measure=measure,
        )

        self.assertEqual(requested, [-30.0, -29.0])
        self.assertEqual(hit.output_power.dbm, -20.0)
        self.assertEqual([probe.source_power.dbm for probe in probes], [-31.0, -30.0, -29.0])

    def test_observer_runs_before_the_measurement_callback(self):
        probes = [_probe(-31.0, -21.0)]
        order = []

        def observe(decision):
            order.append(("select", decision.source_power))

        def measure(source_power):
            order.append(("measure", source_power))
            probe = _probe(source_power, source_power + 10.0)
            probes.append(probe)
            return probe

        search_target(
            probes,
            -20.0,
            source_power_max_dbm=20.0,
            gain_estimate_db=1.0,
            max_attempts=5,
            measure=measure,
            on_source_selected=observe,
        )

        self.assertEqual(order, [("select", -30.0), ("measure", -30.0)])

    def test_attempt_limit_reports_the_bracket_it_reached(self):
        probes = [_probe(-40.0, -21.0), _probe(-20.0, -19.0)]

        def measure(source_power):
            probe = _probe(source_power, -20.5)
            probes.append(probe)
            return probe

        with self.assertRaises(DriverMappingSearchExhausted) as caught:
            search_target(
                probes,
                -20.0,
                source_power_max_dbm=20.0,
                gain_estimate_db=1.0,
                max_attempts=1,
                measure=measure,
            )

        self.assertEqual(caught.exception.kind, "attempt_limit")
        self.assertEqual(caught.exception.candidates, ())
        self.assertEqual(caught.exception.bracket_source_dbm, (-30.0, -20.0))

    def test_measurement_cancellation_propagates_without_being_rewritten(self):
        class _Stop(Exception):
            pass

        probes = [_probe(-31.0, -21.0)]

        def measure(_source_power):
            raise _Stop("用户停止")

        with self.assertRaises(_Stop):
            search_target(
                probes,
                -20.0,
                source_power_max_dbm=20.0,
                gain_estimate_db=1.0,
                max_attempts=5,
                measure=measure,
            )


if __name__ == "__main__":
    unittest.main()
