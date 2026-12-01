"""装配时下发 RBW/VBW 的默认值、回读校验与仿真侧继承行为。

带宽是固定测量条件而不是用户可设参数：线损、驱动映射、主功放三个阶段复用同一台
频谱仪，装配时设一次之后由仪器内部状态继承。本文件锁定三件事：

1. 常量是唯一出处，且落在设备规格与步进网格内；
2. 下发后必须回读比对——本机型对越界值静默钳位且不报错，只看“写入没异常”会在
   毫无提示的情况下用错误的带宽测完整个运行；
3. 仿真设备与真机一样保留带宽状态，跨 span/频率改动不重置，这样离线测试验证的
   是同一套继承语义。
"""

import unittest
from unittest.mock import patch

from application.errors import DeviceCapabilityError, MeasurementError, ProtocolError
from instrument.drivers import ScpiSpectrumAnalyzerDriver
from instrument.measurement_factory import create_measurement_port
from instrument.spectrum_bandwidth import (
    DEFAULT_RESOLUTION_BANDWIDTH_HZ,
    DEFAULT_VIDEO_BANDWIDTH_HZ,
    SPECTRUM_RBW_MAX_HZ,
    SPECTRUM_RBW_MIN_HZ,
    SPECTRUM_VBW_MAX_HZ,
    SPECTRUM_VBW_MIN_HZ,
    SpectrumAnalyzerBandwidthError,
    apply_spectrum_analyzer_bandwidth,
    require_supported_spectrum_analyzer,
)
from instrument.simulation import CommandRecorder, SimulatedSpectrumAnalyzer
from instrument.transport import MockScpiTransport, ScpiTransportTimeoutError


class _BandwidthTransport(MockScpiTransport):
    """带状态的 SCPI 替身：写入后回读值随设备状态变化。"""

    def __init__(self, responses=None, *, clamp_rbw=False, clamp_vbw=False, sticky_auto=False):
        responses = dict(responses or {})
        self._rbw = float(responses.get("BAND:RES?", 3e6))
        self._vbw = float(responses.get("BAND:VID?", 1e6))
        self._rbw_auto = responses.get("BAND:RES:AUTO?", "1").upper() in {"1", "+1", "ON"}
        self._vbw_auto = responses.get("BAND:VID:AUTO?", "1").upper() in {"1", "+1", "ON"}
        self._clamp_rbw = clamp_rbw
        self._clamp_vbw = clamp_vbw
        self._sticky_auto = sticky_auto
        super().__init__(responses)

    def write(self, command):
        super().write(command)
        key, _, value = command.partition(" ")
        if key == "BAND:RES" and not self._clamp_rbw:
            self._rbw = float(value)
        elif key == "BAND:RES" and self._clamp_rbw:
            self._rbw = 20e6
        elif key == "BAND:VID" and not self._clamp_vbw:
            self._vbw = float(value)
        elif key == "BAND:VID" and self._clamp_vbw:
            self._vbw = 1e6
        elif key == "BAND:RES:AUTO" and not self._sticky_auto:
            self._rbw_auto = value.upper() in {"1", "+1", "ON"}
        elif key == "BAND:VID:AUTO" and not self._sticky_auto:
            self._vbw_auto = value.upper() in {"1", "+1", "ON"}
        if key == "BAND:RES" and self._clamp_rbw and self._rbw == 20e6:
            # 只模拟设备对目标值的第一次静默钳位；恢复原值仍应成功。
            self._clamp_rbw = False

    def query(self, command):
        if command == "BAND:RES?":
            self.responses[command] = repr(self._rbw)
        elif command == "BAND:VID?":
            self.responses[command] = repr(self._vbw)
        elif command == "BAND:RES:AUTO?":
            self.responses[command] = "1" if self._rbw_auto else "0"
        elif command == "BAND:VID:AUTO?":
            self.responses[command] = "1" if self._vbw_auto else "0"
        return super().query(command)


class BandwidthDefaultsTests(unittest.TestCase):
    def test_defaults_are_the_documented_measurement_conditions(self):
        self.assertEqual(DEFAULT_RESOLUTION_BANDWIDTH_HZ, 1e6)
        self.assertEqual(DEFAULT_VIDEO_BANDWIDTH_HZ, 300e3)

    def test_defaults_sit_inside_the_device_specification(self):
        for value, minimum, maximum, label in (
            (DEFAULT_RESOLUTION_BANDWIDTH_HZ, SPECTRUM_RBW_MIN_HZ, SPECTRUM_RBW_MAX_HZ, "RBW"),
            (DEFAULT_VIDEO_BANDWIDTH_HZ, SPECTRUM_VBW_MIN_HZ, SPECTRUM_VBW_MAX_HZ, "VBW"),
        ):
            with self.subTest(label=label):
                self.assertGreaterEqual(value, minimum)
                self.assertLessEqual(value, maximum)


class ApplyBandwidthTests(unittest.TestCase):
    def _driver(self, responses=None, **limits):
        transport = _BandwidthTransport({
            "BAND:RES?": "3000000", "BAND:VID?": "1000000",
            "BAND:RES:AUTO?": "1", "BAND:VID:AUTO?": "1", **(responses or {})
        })
        driver = ScpiSpectrumAnalyzerDriver(transport, **limits)
        driver.connect()
        return driver, transport

    def test_applies_defaults_and_returns_the_device_values(self):
        driver, transport = self._driver()
        rbw, vbw = apply_spectrum_analyzer_bandwidth(driver)
        self.assertEqual(transport.writes, ["BAND:RES:AUTO OFF", "BAND:VID:AUTO OFF", "BAND:RES 1e+06", "BAND:VID 300000"])
        self.assertEqual((rbw, vbw), (1e6, 300e3))

    def test_rejects_a_value_the_device_clamped(self):
        """设备把 1 MHz 钳成 20 MHz 时必须失败，不能带着错误带宽继续测量。"""
        transport = _BandwidthTransport({"BAND:RES:AUTO?": "0"}, clamp_rbw=True)
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        with self.assertRaises(SpectrumAnalyzerBandwidthError) as raised:
            apply_spectrum_analyzer_bandwidth(driver)
        self.assertIn("BAND:RES?", str(raised.exception))
        self.assertEqual(transport._rbw, 3e6, "失败后应恢复初始化前的 RBW")
        self.assertFalse(transport._rbw_auto, "失败后应恢复初始化前的 RBW 手动模式")
        self.assertTrue(transport._vbw_auto, "失败后应恢复初始化前的 VBW 自动模式")
        self.assertTrue(issubclass(SpectrumAnalyzerBandwidthError, MeasurementError))
        self.assertTrue(issubclass(SpectrumAnalyzerBandwidthError, ValueError))

    def test_rejects_a_video_bandwidth_the_device_ignored(self):
        transport = _BandwidthTransport(clamp_vbw=True)
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        with self.assertRaisesRegex(SpectrumAnalyzerBandwidthError, "BAND:VID?"):
            apply_spectrum_analyzer_bandwidth(driver)

    def test_persistent_clamp_is_reported_as_both_setup_and_restore_failure(self):
        transport = _BandwidthTransport(
            {"BAND:RES:AUTO?": "0", "BAND:VID:AUTO?": "0"}, clamp_rbw=True
        )
        original_write = transport.write

        def write(command):
            if command.startswith("BAND:RES "):
                transport._rbw = 20e6
                MockScpiTransport.write(transport, command)
                return
            original_write(command)

        transport.write = write
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        with self.assertRaises(SpectrumAnalyzerBandwidthError) as raised:
            apply_spectrum_analyzer_bandwidth(driver)
        self.assertTrue(any("恢复" in note for note in getattr(raised.exception, "__notes__", ())))

    def test_tolerates_numeric_formatting_from_the_device(self):
        driver, _ = self._driver({"BAND:RES?": "1000000.0", "BAND:VID?": "300000.0"})
        self.assertEqual(apply_spectrum_analyzer_bandwidth(driver), (1e6, 300e3))

    def test_out_of_range_value_fails_before_any_write(self):
        """驱动收到规格范围后越界在写入前失败，不依赖设备端的静默钳位。"""
        driver, transport = self._driver(max_resolution_bandwidth_hz=20e6)
        with self.assertRaises(ValueError):
            driver.set_resolution_bandwidth_hz(30e6)
        self.assertEqual(transport.writes, [])

    def test_driver_rejects_non_positive_values_before_write(self):
        driver, transport = self._driver()
        for value in (0, -1, float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                driver.set_resolution_bandwidth_hz(value)
        self.assertEqual(transport.writes, [])

    def test_auto_mode_is_disabled_and_verified(self):
        transport = _BandwidthTransport()
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        apply_spectrum_analyzer_bandwidth(driver)
        self.assertEqual(
            transport.writes[:4],
            ["BAND:RES:AUTO OFF", "BAND:VID:AUTO OFF", "BAND:RES 1e+06", "BAND:VID 300000"],
        )

    def test_auto_mode_remaining_on_is_rejected(self):
        transport = _BandwidthTransport({
            "BAND:RES?": "3000000", "BAND:VID?": "1000000",
            "BAND:RES:AUTO?": "1", "BAND:VID:AUTO?": "0",
        }, sticky_auto=True)
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        with self.assertRaisesRegex(SpectrumAnalyzerBandwidthError, "自动模式"):
            apply_spectrum_analyzer_bandwidth(driver)

    def test_invalid_numeric_reply_is_a_protocol_error(self):
        transport = MockScpiTransport({
            "BAND:RES?": "nan", "BAND:VID?": "1000000",
        })
        driver = ScpiSpectrumAnalyzerDriver(transport)
        driver.connect()
        with self.assertRaisesRegex(ProtocolError, r"BAND:RES\?.*nan"):
            apply_spectrum_analyzer_bandwidth(driver)
        self.assertEqual(transport.writes, [])

    def test_setup_deadline_expiry_preserves_time_for_recovery(self):
        driver, transport = self._driver({"BAND:RES:AUTO?": "0", "BAND:VID:AUTO?": "0"})
        elapsed = 0.0
        original_write = transport.write

        def write(command):
            nonlocal elapsed
            original_write(command)
            if command == "BAND:RES 1e+06":
                elapsed += 5.0
            elif elapsed >= 5.0:
                elapsed += transport.timeout_s

        with patch.object(transport, "write", side_effect=write), patch(
            "instrument.spectrum_bandwidth.monotonic", side_effect=lambda: elapsed
        ):
            with self.assertRaises(ScpiTransportTimeoutError) as raised:
                apply_spectrum_analyzer_bandwidth(driver)
        self.assertEqual(raised.exception.command_summary, "BAND:VID")
        self.assertFalse(getattr(raised.exception, "__notes__", ()))
        self.assertEqual(transport._rbw, 3e6)
        self.assertLess(elapsed, 10.0)

    def test_identity_must_be_verified_before_bandwidth_commands(self):
        require_supported_spectrum_analyzer("Ceyear Technologies,4082F,SERIAL,1")
        for identity in ("Keysight,N9020A,SERIAL,1", "Ceyear,4081,SERIAL,1", ""):
            with self.subTest(identity=identity), self.assertRaises(DeviceCapabilityError):
                require_supported_spectrum_analyzer(identity)


class SimulationBandwidthStateTests(unittest.TestCase):
    """仿真器的带宽是持续状态：设一次之后 span/频率改动都不会改回去。"""

    def test_simulated_analyzer_keeps_bandwidth_across_span_and_frequency_changes(self):
        recorder = CommandRecorder()
        analyzer = SimulatedSpectrumAnalyzer(recorder=recorder)
        analyzer.connect()
        apply_spectrum_analyzer_bandwidth(analyzer)
        analyzer.set_center_frequency_hz(2.3e9)
        analyzer.set_span_hz(10e6)
        analyzer.set_center_frequency_hz(1.5e9)
        self.assertEqual(analyzer.resolution_bandwidth_hz, 1e6)
        self.assertEqual(analyzer.video_bandwidth_hz, 300e3)
        self.assertEqual(
            [action for _device, action, _value in recorder.commands],
            [
                "connect",
                "read_resolution_bandwidth_hz", "read_video_bandwidth_hz",
                "read_resolution_bandwidth_auto", "read_video_bandwidth_auto",
                "resolution_bandwidth_auto", "video_bandwidth_auto",
                "resolution_bandwidth_hz", "video_bandwidth_hz",
                "read_resolution_bandwidth_hz", "read_video_bandwidth_hz",
                "read_resolution_bandwidth_auto", "read_video_bandwidth_auto",
                "center_frequency_hz", "span_hz", "center_frequency_hz",
            ],
        )

    def test_simulated_analyzer_reports_initial_bandwidth(self):
        analyzer = SimulatedSpectrumAnalyzer()
        analyzer.connect()
        self.assertEqual(analyzer.read_resolution_bandwidth_hz(), 3e6)
        self.assertEqual(analyzer.read_video_bandwidth_hz(), 1e6)

    def test_simulated_query_failure_is_not_ignored(self):
        analyzer = SimulatedSpectrumAnalyzer()
        analyzer.connect()
        analyzer.inject_failure("read_video_bandwidth_hz", phase="query")
        with self.assertRaises(RuntimeError):
            apply_spectrum_analyzer_bandwidth(analyzer)


class SimulationAssemblyAppliesBandwidthTests(unittest.TestCase):
    def test_simulation_assembly_configures_bandwidth_once(self):
        port = create_measurement_port(mode="simulation")
        analyzer = port.session.spectrum_analyzer
        self.assertEqual(analyzer.resolution_bandwidth_hz, 1e6)
        self.assertEqual(analyzer.video_bandwidth_hz, 300e3)
        self.assertEqual(port.close_all(), [])


if __name__ == "__main__":
    unittest.main()
