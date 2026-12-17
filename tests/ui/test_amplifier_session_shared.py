"""Shared amplifier result state and QML session buffer ownership."""

import unittest

from presentation.qt.plot_figure import compression_target_bands
from presentation.qt.quick.measurement_session import AmplifierSession
from presentation.qt.realtime_buffer import AmplifierResults


class AmplifierSessionSharedStateTests(unittest.TestCase):
    def test_the_quick_session_reuses_the_same_amplifier_result_state(self):
        self.assertIs(AmplifierSession.buffer_type, AmplifierResults)

    def test_result_state_owns_compression_target_bands_per_frequency(self):
        results = AmplifierResults()
        results.store({
            "frequency": "2.4",
            "small_signal_gain_db": 30.0,
            "compression_type": "3dB",
            "sweep_data": {"output_power_dut": [10]},
        })
        results.store({
            "frequency": "3.5",
            "small_signal_gain_db": 35.0,
            "compression_type": "1dB",
            "sweep_data": {"output_power_dut": [11]},
        })

        self.assertEqual(
            results.bands_for(2.4), compression_target_bands(30.0, "3dB")
        )
        self.assertEqual(
            results.bands_for(3.5), compression_target_bands(35.0, "1dB")
        )
        results.select(0)
        current = results.current()
        self.assertEqual(
            results.bands_for(current["frequency"]),
            compression_target_bands(30.0, "3dB"),
        )

    def test_points_without_compression_facts_do_not_fabricate_target_bands(self):
        results = AmplifierResults()
        results.store({"frequency": "2.4", "sweep_data": {"output_power_dut": [10]}})
        self.assertEqual(results.bands_for(2.4), ())
        results.store({
            "frequency": "2.4",
            "small_signal_gain_db": 28.0,
            "compression_type": "3dB",
            "sweep_data": {"output_power_dut": [10]},
        })
        self.assertEqual(
            results.bands_for(2.4), compression_target_bands(28.0, "3dB")
        )

    def test_clearing_the_display_drops_target_bands_and_pending_flag(self):
        results = AmplifierResults()
        results.store({
            "frequency": "2.4",
            "small_signal_gain_db": 30.0,
            "compression_type": "3dB",
            "sweep_data": {"output_power_dut": [10]},
        })
        self.assertTrue(results.bands_for(2.4))
        self.assertTrue(results.pending)

        results.clear()

        self.assertEqual(results.frequencies, [])
        self.assertEqual(results.bands_for(2.4), ())
        self.assertTrue(results.pending)
        results.flush()
        self.assertFalse(results.pending)


if __name__ == "__main__":
    unittest.main()
